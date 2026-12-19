"""Approval state machine (QQ private + MC private channels, SQLite backed).

The verification code never enters LLM context: it is generated here, sent via
the ops adapter private chat, hashed at rest, consumed atomically, and only the
request id / hash appear in audit logs.

``admin_name`` is always the configured owner (the sole approver). Everyone
else is recorded as ``requester`` (or ``proxy`` when delegated) and can never
approve a request. When a :class:`StateStore` is supplied, SQLite is the
authority for requests, decisions, attempts and execution claims; restarting
invalidates pending/undecided requests and marks interrupted executions as
unknown. Without a StateStore the manager behaves as an ephemeral test double.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable, Protocol

from .config import ApprovalConfig
from .state import StateStore

CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def normalize_code(text: str) -> str:
    value = "".join(ch for ch in (text or "").upper() if ch.isalnum())
    value = value.replace("O", "0").replace("I", "1").replace("L", "1")
    return value


def format_code(code: str) -> str:
    if len(code) > 4:
        return code[:4] + "-" + code[4:]
    return code


def hash_code(code: str) -> str:
    return hashlib.sha256(normalize_code(code).encode("utf-8")).hexdigest()


@dataclass
class Pending:
    request_id: str
    admin_name: str  # sole approver (configured owner)
    admin_identity: tuple[str, str]  # (ops adapter_id, user_id)
    server_id: str
    command: str
    command_hash: str
    tier: str
    code_hash: str
    created_at: float
    expires_at: float
    attempts: int = 0
    state: str = "pending"  # pending | consumed | approved | rejected | expired | canceled | invalidated
    channel: str = "qq_private"
    target_hash: str = ""
    requester: str = ""
    proxy: str = ""

    @property
    def approver(self) -> str:
        return self.admin_name

    def public_view(self) -> dict:
        return {
            "request_id": self.request_id,
            "approver": self.admin_name,
            "requester": self.requester,
            "proxy": self.proxy,
            "server_id": self.server_id,
            "command": self.command,
            "tier": self.tier,
            "state": self.state,
            "attempts": self.attempts,
            "expires_in": max(0, int(self.expires_at - time.monotonic())),
        }


@dataclass
class ReplyResult:
    kind: str  # consumed | approved | rejected | wrong_code | no_pending | not_admin | expired | invalidated | already_processed
    message: str
    pending: Pending | None = None


class ApprovalChannel(Protocol):
    name: str

    async def deliver(self, pending: Pending, code: str) -> bool:
        """Deliver the code/prompt to the admin. Return False if delivery failed."""


@dataclass
class InMemoryChannel:
    """Test channel that records deliveries."""

    name: str = "memory"
    delivered: list[tuple[Pending, str]] = field(default_factory=list)
    fail: bool = False

    async def deliver(self, pending: Pending, code: str) -> bool:
        if self.fail:
            return False
        self.delivered.append((pending, code))
        return True


class ApprovalManager:
    def __init__(
        self,
        config: ApprovalConfig,
        clock: Callable[[], float] = time.monotonic,
        code_factory: Callable[[int], str] | None = None,
        state: StateStore | None = None,
    ):
        self.config = config
        self.clock = clock
        self.code_factory = code_factory or self._random_code
        self.state = state
        self._lock = threading.RLock()
        self._pending: dict[str, Pending] = {}
        self._by_admin: dict[str, str] = {}
        self._records: dict[str, dict] = {}
        self._claims: set[str] = set()
        if self.state is not None:
            self._load_state()

    def _random_code(self, length: int) -> str:
        return "".join(secrets.choice(CROCKFORD) for _ in range(length))

    # ------------------------------------------------------------------ persistence
    def _load_state(self) -> None:
        assert self.state is not None
        now = self.clock()
        with self.state.transaction() as conn:
            rows = conn.execute("SELECT * FROM approval").fetchall()
            for row in rows:
                record = dict(row)
                if record["state"] == "pending":
                    record["state"] = "invalidated"
                    conn.execute("UPDATE approval SET state='invalidated' WHERE request_id=?", (row["request_id"],))
                elif record["state"] in {"approved", "consumed"} and record["execution_state"] == "claimed":
                    record["execution_state"] = "unknown"
                    conn.execute(
                        "UPDATE approval SET execution_state='unknown' WHERE request_id=?", (row["request_id"],)
                    )
                elif record["state"] in {"approved", "consumed"} and record["execution_state"] == "none":
                    # decision existed before restart but execution never claimed: it must not be executed later
                    record["state"] = "expired"
                    conn.execute("UPDATE approval SET state='expired' WHERE request_id=?", (row["request_id"],))
                self._records[record["request_id"]] = record

    def _persist_new(self, pending: Pending) -> None:
        if self.state is None:
            return
        with self.state.transaction() as conn:
            conn.execute(
                """
                INSERT INTO approval(request_id, admin_name, admin_adapter, admin_user, requester, proxy,
                                     server_id, command, command_hash, tier, target_hash, code_hash,
                                     created_at, expires_at, state, channel, execution_state)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'none')
                """,
                (
                    pending.request_id, pending.admin_name, pending.admin_identity[0], pending.admin_identity[1],
                    pending.requester, pending.proxy, pending.server_id, pending.command, pending.command_hash,
                    pending.tier, pending.target_hash, pending.code_hash, pending.created_at, pending.expires_at,
                    pending.state, pending.channel,
                ),
            )

    def _persist_fields(self, request_id: str, **fields) -> None:
        if self.state is None or not fields:
            return
        cols = ", ".join(f"{key}=?" for key in fields)
        with self.state.transaction() as conn:
            conn.execute(f"UPDATE approval SET {cols} WHERE request_id=?", (*fields.values(), request_id))

    @staticmethod
    def _pending_from_row(row: dict) -> Pending:
        return Pending(
            request_id=row["request_id"],
            admin_name=row["admin_name"],
            admin_identity=(row.get("admin_adapter", ""), row.get("admin_user", "")),
            server_id=row["server_id"],
            command=row["command"],
            command_hash=row["command_hash"],
            tier=row["tier"],
            code_hash=row["code_hash"],
            created_at=float(row["created_at"]),
            expires_at=float(row["expires_at"]),
            attempts=int(row.get("attempts", 0) or 0),
            state=row["state"],
            channel=row.get("channel", "qq_private"),
            target_hash=row.get("target_hash", ""),
            requester=row.get("requester", ""),
            proxy=row.get("proxy", ""),
        )

    def _transition(self, pending: Pending, new_state: str, decided_channel: str = "", decided_at: float | None = None) -> bool:
        """Atomically move pending -> final state; only the first caller wins."""

        decided_at = self.clock() if decided_at is None else decided_at
        if self.state is not None:
            with self.state.transaction() as conn:
                cur = conn.execute(
                    "UPDATE approval SET state=?, decided_channel=?, decided_at=? "
                    "WHERE request_id=? AND state='pending'",
                    (new_state, decided_channel, decided_at, pending.request_id),
                )
                won = cur.rowcount == 1
        else:
            won = pending.state == "pending"
        if won:
            pending.state = new_state
            rec = self._records.get(pending.request_id)
            if rec is not None:
                rec["state"] = new_state
                rec["decided_channel"] = decided_channel
                rec["decided_at"] = decided_at
        return won

    def get(self, request_id: str) -> dict | None:
        if self.state is not None:
            rows = self.state.query("SELECT * FROM approval WHERE request_id=?", (request_id,))
            return dict(rows[0]) if rows else None
        rec = self._records.get(request_id)
        return dict(rec) if rec else None

    # ------------------------------------------------------------------ lifecycle
    def create(
        self,
        admin_name: str,
        ops_identity: tuple[str, str],
        server_id: str,
        command: str,
        tier: str = "T2",
        target_hash: str = "",
        requester: str = "",
        proxy: str = "",
    ) -> tuple[Pending, str]:
        """Create a pending request. Returns (pending, plain_code)."""

        with self._lock:
            if self.config.one_pending_per_admin:
                old_id = self._by_admin.get(admin_name)
                if old_id and old_id in self._pending:
                    old = self._pending[old_id]
                    if old.state == "pending":
                        self._transition(old, "canceled")

            now = self.clock()
            code = self.code_factory(self.config.code_length)
            pending = Pending(
                request_id=uuid.uuid4().hex[:12],
                admin_name=admin_name,
                admin_identity=ops_identity,
                server_id=server_id,
                command=command,
                command_hash=hashlib.sha256(command.encode("utf-8")).hexdigest(),
                tier=tier,
                code_hash=hash_code(code),
                created_at=now,
                expires_at=now + self.config.ttl_seconds,
                target_hash=target_hash,
                requester=requester,
                proxy=proxy,
            )
            self._pending[pending.request_id] = pending
            self._by_admin[admin_name] = pending.request_id
            self._records[pending.request_id] = {
                "request_id": pending.request_id,
                "admin_name": pending.admin_name,
                "admin_adapter": pending.admin_identity[0],
                "admin_user": pending.admin_identity[1],
                "requester": requester,
                "proxy": proxy,
                "server_id": server_id,
                "command": command,
                "command_hash": pending.command_hash,
                "tier": tier,
                "target_hash": target_hash,
                "code_hash": pending.code_hash,
                "created_at": now,
                "expires_at": pending.expires_at,
                "state": "pending",
                "channel": pending.channel,
                "decided_channel": "",
                "decided_at": None,
                "attempts": 0,
                "execution_state": "none",
                "execution_key": "",
                "result_summary": "",
            }
            self._persist_new(pending)
            return pending, code

    def cancel(self, pending: Pending, state: str = "canceled") -> None:
        with self._lock:
            if pending.state == "pending":
                self._transition(pending, state)

    def pending_for_admin(self, admin_name: str) -> Pending | None:
        if self.state is not None:
            rows = self.state.query(
                "SELECT * FROM approval WHERE admin_name=? AND state='pending' "
                "ORDER BY created_at DESC LIMIT 1",
                (admin_name,),
            )
            if not rows:
                return None
            row = dict(rows[0])
            pending = self._pending.get(row["request_id"])
            if pending is None:
                pending = self._pending_from_row(row)
                self._pending[pending.request_id] = pending
            return pending
        rid = self._by_admin.get(admin_name)
        return self._pending.get(rid) if rid else None

    def expire_stale(self) -> None:
        now = self.clock()
        with self._lock:
            for pending in self._pending.values():
                if pending.state == "pending" and now >= pending.expires_at:
                    self._transition(pending, "expired")

    # ------------------------------------------------------------------ replies
    def verify_reply(self, adapter_id: str, user_id: str, text: str, admin_name: str | None) -> ReplyResult:
        """Verify a code reply arriving on the ops adapter private chat."""

        with self._lock:
            if not admin_name:
                return ReplyResult("not_admin", "非管理员回复无效")
            pending = self.pending_for_admin(admin_name)
            if pending is None:
                return ReplyResult("no_pending", "当前没有待审批的请求")
            if not pending.admin_identity[0] or pending.admin_identity != (adapter_id, user_id):
                return ReplyResult("not_admin", "只能由服主本人在 ops 私聊确认")
            if pending.state != "pending":
                if pending.state in {"approved", "consumed", "rejected"}:
                    return ReplyResult("already_processed", "该请求已处理")
                return ReplyResult(pending.state if pending.state in {"expired", "canceled", "invalidated"} else "expired", "该审批已失效")
            if self.clock() >= pending.expires_at:
                self._transition(pending, "expired")
                return ReplyResult("expired", "审批已过期")

            normalized = normalize_code(text)
            expected = pending.code_hash
            if not hmac.compare_digest(hash_code(normalized), expected):
                pending.attempts += 1
                self._persist_fields(pending.request_id, attempts=pending.attempts)
                rec = self._records.get(pending.request_id)
                if rec is not None:
                    rec["attempts"] = pending.attempts
                if pending.attempts >= self.config.max_attempts:
                    self._transition(pending, "canceled")
                    return ReplyResult("invalidated", "验证码错误次数过多，审批已作废")
                return ReplyResult("wrong_code", f"验证码错误（还可尝试 {self.config.max_attempts - pending.attempts} 次）")

            if not self._transition(pending, "consumed", decided_channel="qq_private"):
                return ReplyResult("already_processed", "该请求已处理")
            return ReplyResult("consumed", "已确认", pending)

    def decide_mc(self, request_id: str, decision: str, actor_name: str | None) -> ReplyResult:
        """MC owner approval command: decision is ``approve`` or ``reject``."""

        if decision not in {"approve", "reject"}:
            return ReplyResult("bad_params", "审批决定只能是批准或拒绝")
        with self._lock:
            pending = self._pending.get(request_id)
            if pending is None:
                rec = self.get(request_id)
                if rec is None:
                    return ReplyResult("no_pending", "没有该申请")
                state = rec.get("state", "")
                if state == "pending":
                    pending = self._pending_from_row(rec)
                    self._pending[request_id] = pending
                elif state in {"approved", "consumed", "rejected"}:
                    return ReplyResult("already_processed", "该申请已处理")
                elif state == "invalidated":
                    return ReplyResult("invalidated", "该申请已失效（重启后旧待批作废）")
                else:
                    return ReplyResult("expired", "该申请已失效")
            if not actor_name or actor_name != pending.admin_name:
                return ReplyResult("not_admin", "只有服主本人可以审批")
            if pending.state != "pending":
                if pending.state in {"approved", "consumed", "rejected"}:
                    return ReplyResult("already_processed", "该申请已处理")
                if pending.state == "invalidated":
                    return ReplyResult("invalidated", "该申请已失效")
                return ReplyResult("expired", "该申请已失效")
            if self.clock() >= pending.expires_at:
                self._transition(pending, "expired")
                return ReplyResult("expired", "审批已过期")
            target_state = "approved" if decision == "approve" else "rejected"
            if not self._transition(pending, target_state, decided_channel="mc_private"):
                return ReplyResult("already_processed", "该申请已处理")
            return ReplyResult(target_state, "已批准" if decision == "approve" else "已拒绝", pending)

    # ------------------------------------------------------------------ execution claims
    def claim_execution(self, request_id: str) -> bool:
        """Atomically claim the single execution slot for an approved request."""

        with self._lock:
            now = self.clock()
            if self.state is not None:
                with self.state.transaction() as conn:
                    cur = conn.execute(
                        "UPDATE approval SET execution_state='claimed', execution_key=? "
                        "WHERE request_id=? AND state IN ('approved','consumed') "
                        "AND execution_state='none' AND expires_at > ?",
                        (uuid.uuid4().hex, request_id, now),
                    )
                    won = cur.rowcount == 1
            else:
                pending = self._pending.get(request_id)
                won = bool(
                    pending
                    and pending.state in {"approved", "consumed"}
                    and request_id not in self._claims
                    and pending.expires_at > now
                )
                if won:
                    self._claims.add(request_id)
            if won:
                rec = self._records.get(request_id)
                if rec is not None:
                    rec["execution_state"] = "claimed"
            return won

    def finish_execution(self, request_id: str, status: str, summary: str = "") -> None:
        if status not in {"done", "failed", "unknown"}:
            raise ValueError("invalid execution status")
        with self._lock:
            if self.state is not None:
                with self.state.transaction() as conn:
                    conn.execute(
                        "UPDATE approval SET execution_state=?, result_summary=? "
                        "WHERE request_id=? AND execution_state='claimed'",
                        (status, summary[:200], request_id),
                    )
            rec = self._records.get(request_id)
            if rec is not None and rec.get("execution_state") == "claimed":
                rec["execution_state"] = status
                rec["result_summary"] = summary[:200]

    def execution_key(self, request_id: str) -> str:
        """Stable idempotency key fixed when the execution slot was claimed."""

        rec = self.get(request_id)
        return str(rec.get("execution_key", "")) if rec else ""

    def execution_state(self, request_id: str) -> str:
        rec = self.get(request_id)
        return str(rec.get("execution_state", "none")) if rec else "none"
