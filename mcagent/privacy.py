"""Item-level privacy consent and audience filtering (G02b / G02c / G11).

Consent rows store only owner identity references, item references, audience and
binding version — never private text. Grants are derived from the current
binding version, so unbinding invalidates them and rebinding never restores old
grants. Unknown audiences fail closed to public items only.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from .identity import IdentityService
from .state import StateStore

VALID_AUDIENCE_KINDS = {"qq_group", "qq_private", "mc_public"}


@dataclass(frozen=True)
class Audience:
    kind: str
    id: str = ""

    def valid(self) -> bool:
        if self.kind not in VALID_AUDIENCE_KINDS:
            return False
        if self.kind in {"qq_group", "qq_private"}:
            return bool(self.id.strip())
        if self.kind == "mc_public":
            return True
        return False


@dataclass(frozen=True)
class Item:
    owner: tuple[str, str]
    ref: str
    text: str = ""
    public: bool = False


@dataclass(frozen=True)
class GrantOutcome:
    ok: bool
    message: str = ""


class ConsentStore:
    def __init__(
        self,
        state: StateStore,
        identity: IdentityService,
        clock: Callable[[], float] = time.time,
    ):
        self.state = state
        self.identity = identity
        self.clock = clock

    # ------------------------------------------------------------------ binding versions
    def _version_row(self, owner: tuple[str, str]) -> tuple[int, bool]:
        """Binding versions are owned here only; identity bindings are never a fallback."""

        rows = self.state.query(
            "SELECT version, bound FROM binding_version WHERE adapter_id=? AND user_id=?",
            owner,
        )
        if not rows:
            return 0, False
        return int(rows[0]["version"]), bool(rows[0]["bound"])

    def _current_version(self, owner: tuple[str, str]) -> int:
        version, _ = self._version_row(owner)
        if version == 0:
            return 1
        return version

    def on_binding_changed(self, owner: tuple[str, str], still_bound: bool) -> int:
        """Bump the binding version; all earlier grants become unusable."""

        version, _ = self._version_row(owner)
        new_version = version + 1 if version > 0 else 2
        with self.state.transaction() as conn:
            conn.execute(
                """
                INSERT INTO binding_version(adapter_id, user_id, version, bound, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(adapter_id, user_id) DO UPDATE SET
                    version=excluded.version, bound=excluded.bound, updated_at=excluded.updated_at
                """,
                (owner[0], owner[1], new_version, 1 if still_bound else 0, self.clock()),
            )
        return new_version

    def _owner_bound(self, owner: tuple[str, str]) -> bool:
        return bool(self.identity.bindings_for(owner[0], owner[1]))

    # ------------------------------------------------------------------ grants
    def grant(
        self,
        owner: tuple[str, str],
        item_ref: str,
        audience: Audience,
        granter: tuple[str, str],
    ) -> GrantOutcome:
        ref = str(item_ref or "").strip()
        if not ref:
            return GrantOutcome(False, "缺少事项")
        if granter != owner:
            return GrantOutcome(False, "只有本人可以授权自己的事项")
        if not self._owner_bound(owner):
            return GrantOutcome(False, "当前没有有效绑定，无法授权")
        if not isinstance(audience, Audience) or not audience.valid():
            return GrantOutcome(False, "授权受众无效")
        version = self._current_version(owner)
        existing = self.state.query(
            """
            SELECT id FROM consent
            WHERE owner_adapter=? AND owner_user=? AND item_ref=? AND audience_kind=?
              AND audience_id=? AND binding_version=? AND revoked_at IS NULL
            """,
            (owner[0], owner[1], ref, audience.kind, audience.id, version),
        )
        if existing:
            return GrantOutcome(True, "已授权")
        with self.state.transaction() as conn:
            conn.execute(
                """
                INSERT INTO consent(owner_adapter, owner_user, item_ref, audience_kind, audience_id,
                                    binding_version, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (owner[0], owner[1], ref, audience.kind, audience.id, version, self.clock()),
            )
        return GrantOutcome(True, "已授权")

    def revoke(
        self,
        owner: tuple[str, str],
        item_ref: str,
        audience: Audience | None = None,
    ) -> bool:
        sql = (
            "UPDATE consent SET revoked_at=? WHERE owner_adapter=? AND owner_user=? "
            "AND item_ref=? AND revoked_at IS NULL"
        )
        params: list[Any] = [self.clock(), owner[0], owner[1], item_ref]
        if audience is not None:
            sql += " AND audience_kind=? AND audience_id=?"
            params.extend([audience.kind, audience.id])
        with self.state.transaction() as conn:
            cur = conn.execute(sql, tuple(params))
            return cur.rowcount > 0

    def grants(self, owner: tuple[str, str]) -> list[dict[str, Any]]:
        version = self._current_version(owner)
        if not self._owner_bound(owner):
            return []
        rows = self.state.query(
            """
            SELECT item_ref, audience_kind, audience_id, created_at FROM consent
            WHERE owner_adapter=? AND owner_user=? AND binding_version=? AND revoked_at IS NULL
            """,
            (owner[0], owner[1], version),
        )
        return [dict(row) for row in rows]

    def can_access(
        self,
        owner: tuple[str, str],
        item_ref: str,
        audience: Audience | None,
    ) -> bool:
        if not isinstance(audience, Audience) or not audience.valid():
            return False
        if not self._owner_bound(owner):
            return False
        version = self._current_version(owner)
        rows = self.state.query(
            """
            SELECT 1 FROM consent
            WHERE owner_adapter=? AND owner_user=? AND item_ref=? AND audience_kind=?
              AND audience_id=? AND binding_version=? AND revoked_at IS NULL
            LIMIT 1
            """,
            (owner[0], owner[1], item_ref, audience.kind, audience.id, version),
        )
        return bool(rows)

    # ------------------------------------------------------------------ filtering
    def filter_items(
        self,
        items: Iterable[Item],
        viewer: tuple[str, str],
        audience: Audience | None,
    ) -> list[Item]:
        """Return items visible to ``viewer`` in ``audience`` before model input."""

        result: list[Item] = []
        audience_ok = isinstance(audience, Audience) and audience.valid()
        if not audience_ok:
            # fail closed: unidentifiable audience gets public items only
            return [item for item in items if item.public]
        for item in items:
            if item.public:
                result.append(item)
                continue
            if self.can_access(item.owner, item.ref, audience):
                result.append(item)
        return result
