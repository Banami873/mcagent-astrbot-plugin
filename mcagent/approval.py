"""Approval state machine (QQ private channel; MC channel reserved).

The verification code never enters LLM context: it is generated here, sent via
the ops adapter private chat, hashed at rest, consumed atomically, and only the
request id / hash appear in audit logs.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable, Protocol

from .config import ApprovalConfig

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
    admin_name: str
    admin_identity: tuple[str, str]  # (ops adapter_id, user_id)
    server_id: str
    command: str
    command_hash: str
    tier: str
    code_hash: str
    created_at: float
    expires_at: float
    attempts: int = 0
    state: str = "pending"  # pending | consumed | expired | canceled
    channel: str = "qq_private"
    target_hash: str = ""

    def public_view(self) -> dict:
        return {
            "request_id": self.request_id,
            "admin_name": self.admin_name,
            "server_id": self.server_id,
            "command": self.command,
            "tier": self.tier,
            "state": self.state,
            "attempts": self.attempts,
            "expires_in": max(0, int(self.expires_at - time.monotonic())),
        }


@dataclass
class ReplyResult:
    kind: str  # consumed | wrong_code | no_pending | not_admin | expired | invalidated
    message: str
    pending: Pending | None = None


class ApprovalChannel(Protocol):
    name: str

    async def deliver(self, pending: Pending, code: str) -> bool:
        """Deliver the code to the admin. Return False if delivery failed."""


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
    ):
        self.config = config
        self.clock = clock
        self.code_factory = code_factory or self._random_code
        self._pending: dict[str, Pending] = {}
        self._by_admin: dict[str, str] = {}

    def _random_code(self, length: int) -> str:
        return "".join(secrets.choice(CROCKFORD) for _ in range(length))

    def create(
        self,
        admin_name: str,
        ops_identity: tuple[str, str],
        server_id: str,
        command: str,
        tier: str = "T2",
        target_hash: str = "",
    ) -> tuple[Pending, str]:
        """Create a pending request. Returns (pending, plain_code)."""

        if self.config.one_pending_per_admin:
            old_id = self._by_admin.get(admin_name)
            if old_id and old_id in self._pending:
                old = self._pending[old_id]
                if old.state == "pending":
                    old.state = "canceled"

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
        )
        self._pending[pending.request_id] = pending
        self._by_admin[admin_name] = pending.request_id
        return pending, code

    def cancel(self, pending: Pending, state: str = "canceled") -> None:
        if pending.state == "pending":
            pending.state = state

    def pending_for_admin(self, admin_name: str) -> Pending | None:
        rid = self._by_admin.get(admin_name)
        return self._pending.get(rid) if rid else None

    def expire_stale(self) -> None:
        now = self.clock()
        for pending in self._pending.values():
            if pending.state == "pending" and now >= pending.expires_at:
                pending.state = "expired"

    def verify_reply(self, adapter_id: str, user_id: str, text: str, admin_name: str | None) -> ReplyResult:
        """Verify a reply arriving on the ops adapter private chat.

        ``admin_name`` is the admin bound to (adapter_id, user_id), or None.
        """

        if not admin_name:
            return ReplyResult("not_admin", "非管理员回复无效")
        pending = self.pending_for_admin(admin_name)
        if pending is None:
            return ReplyResult("no_pending", "当前没有待审批的请求")
        if pending.admin_identity != (adapter_id, user_id):
            return ReplyResult("not_admin", "只能由发起审批的管理员本人在 ops 私聊确认")
        if pending.state != "pending":
            return ReplyResult(pending.state if pending.state in {"expired", "canceled"} else "expired", "该审批已失效")
        if self.clock() >= pending.expires_at:
            pending.state = "expired"
            return ReplyResult("expired", "审批已过期")

        normalized = normalize_code(text)
        expected = pending.code_hash
        if not hmac.compare_digest(hash_code(normalized), expected):
            pending.attempts += 1
            if pending.attempts >= self.config.max_attempts:
                pending.state = "canceled"
                return ReplyResult("invalidated", "验证码错误次数过多，审批已作废")
            return ReplyResult("wrong_code", f"验证码错误（还可尝试 {self.config.max_attempts - pending.attempts} 次）")

        pending.state = "consumed"
        return ReplyResult("consumed", "已确认", pending)
