"""Identity, static mapping, admins and pending-mapping registry."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import AdminConfig, Config


@dataclass(frozen=True)
class Actor:
    adapter_id: str
    user_id: str
    role: str  # admin | member | unmapped
    name: str = ""
    mc_name: str = ""

    @property
    def key(self) -> tuple[str, str]:
        return self.adapter_id, self.user_id

    def to_dict(self) -> dict[str, str]:
        return {
            "adapter_id": self.adapter_id,
            "user_id": self.user_id,
            "role": self.role,
            "name": self.name,
            "mc_name": self.mc_name,
        }


class IdentityService:
    """Resolves (adapter_id, user_id) to roles. Identity never comes from tool args."""

    def __init__(self, config: Config, data_dir: str | Path | None = None):
        self.config = config
        self.data_dir = Path(data_dir) if data_dir else None
        self._admins_by_identity: dict[tuple[str, str], AdminConfig] = {}
        self._admins_by_name: dict[str, AdminConfig] = {}
        for admin in config.admins:
            if admin.name:
                self._admins_by_name[admin.name] = admin
            for ident in admin.identities:
                self._admins_by_identity[(ident["adapter_id"], ident["user_id"])] = admin

        self._mapping: dict[tuple[str, str], str] = {}
        for item in config.bridge.mapping:
            adapter_id = str(item.get("adapter_id", "")).strip()
            user_id = str(item.get("user_id", "")).strip()
            mc_name = str(item.get("mc_name", "")).strip()
            if adapter_id and user_id and mc_name:
                self._mapping[(adapter_id, user_id)] = mc_name

        self._pending: dict[tuple[str, str], dict[str, Any]] = {}
        self._load_overlay()
        self._load_pending()

    # ------------------------------------------------------------------ persistence
    def _load_overlay(self) -> None:
        if not self.data_dir:
            return
        path = self.data_dir / "mapping_overlay.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if isinstance(data, dict):
            for item in data.get("mapping", []):
                if isinstance(item, dict):
                    key = (str(item.get("adapter_id", "")), str(item.get("user_id", "")))
                    if all(key) and item.get("mc_name"):
                        self._mapping[key] = str(item["mc_name"])

    def _save_overlay(self) -> None:
        if not self.data_dir:
            return
        self.data_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "mapping": [
                {"adapter_id": a, "user_id": u, "mc_name": mc}
                for (a, u), mc in sorted(self._mapping.items())
            ]
        }
        _atomic_write(self.data_dir / "mapping_overlay.json", payload)

    def _load_pending(self) -> None:
        if not self.data_dir:
            return
        path = self.data_dir / "pending_mapping.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and item.get("adapter_id") and item.get("user_id"):
                    self._pending[(str(item["adapter_id"]), str(item["user_id"]))] = dict(item)

    def _save_pending(self) -> None:
        if not self.data_dir:
            return
        self.data_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write(self.data_dir / "pending_mapping.json", list(self._pending.values()))

    # ------------------------------------------------------------------ queries
    def resolve(self, adapter_id: str, user_id: str, nickname: str = "") -> Actor:
        return self.resolve_any(adapter_id, [user_id], nickname)

    def resolve_any(
        self, adapter_id: str, user_ids: list[str] | tuple[str, ...], nickname: str = ""
    ) -> Actor:
        """Resolve the first matching candidate id (admin wins over member).

        AstrBot plugins such as ``astrbot_plugin_unified_id`` rewrite
        ``sender.user_id`` to a unified uid while the original openid stays in
        the UMO / event extra, so callers pass every known candidate id. The
        returned actor carries the id that actually matched; unmapped actors
        carry the first (most stable) candidate.
        """
        candidates: list[str] = []
        for raw in user_ids:
            uid = str(raw or "").strip()
            if uid and uid not in candidates:
                candidates.append(uid)
        for uid in candidates:
            admin = self._admins_by_identity.get((adapter_id, uid))
            if admin is not None:
                return Actor(adapter_id, uid, "admin", admin.name, admin.mc_name)
        for uid in candidates:
            mc_name = self._mapping.get((adapter_id, uid), "")
            if mc_name:
                return Actor(adapter_id, uid, "member", nickname, mc_name)
        primary = candidates[0] if candidates else ""
        return Actor(adapter_id, primary, "unmapped", nickname, "")

    def ops_identity(self, admin_name: str) -> tuple[str, str] | None:
        admin = self._admins_by_name.get(admin_name)
        if admin is None:
            return None
        ops_ids = set(self.config.adapters.ops)
        for ident in admin.identities:
            if ident["adapter_id"] in ops_ids:
                return ident["adapter_id"], ident["user_id"]
        return None

    def admin_for_identity(self, adapter_id: str, user_id: str) -> AdminConfig | None:
        return self._admins_by_identity.get((adapter_id, user_id))

    def pending_list(self) -> list[dict[str, Any]]:
        return sorted(self._pending.values(), key=lambda x: x.get("last_seen", 0), reverse=True)

    def mapping_list(self) -> list[dict[str, str]]:
        return [
            {"adapter_id": a, "user_id": u, "mc_name": mc}
            for (a, u), mc in sorted(self._mapping.items())
        ]

    # ------------------------------------------------------------------ mutations
    def note_unknown(self, adapter_id: str, user_id: str, nickname: str = "", text: str = "") -> dict[str, Any] | None:
        """Record an unknown (adapter_id, user_id) for later mapping by the admin."""

        actor = self.resolve(adapter_id, user_id, nickname)
        if actor.role != "unmapped":
            return None
        key = (adapter_id, user_id)
        now = time.time()
        entry = self._pending.get(key) or {
            "adapter_id": adapter_id,
            "user_id": user_id,
            "nickname": "",
            "first_seen": now,
            "last_seen": now,
            "count": 0,
            "last_text": "",
        }
        entry["nickname"] = nickname or entry.get("nickname", "")
        entry["last_seen"] = now
        entry["count"] = int(entry.get("count", 0)) + 1
        entry["last_text"] = (text or "")[:80]
        self._pending[key] = entry
        self._save_pending()
        return entry

    def map_user(self, adapter_id: str, user_id: str, mc_name: str) -> None:
        mc_name = mc_name.strip()
        if not mc_name:
            raise ValueError("mc_name 不能为空")
        key = (adapter_id, user_id)
        self._mapping[key] = mc_name
        self._pending.pop(key, None)
        self._save_overlay()
        self._save_pending()


def _atomic_write(path: Path, payload: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
