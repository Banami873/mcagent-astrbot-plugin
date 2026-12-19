"""Identity, static mapping, admins, multi-role bindings and online selection."""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from .config import AdminConfig, Config

MC_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,16}$")


@dataclass(frozen=True)
class Actor:
    adapter_id: str
    user_id: str
    role: str  # admin | member | unmapped
    name: str = ""
    mc_name: str = ""
    mc_names: tuple[str, ...] = ()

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


@dataclass(frozen=True)
class BindOutcome:
    kind: str  # created | exists | conflict | invalid
    message: str
    mc_name: str = ""


@dataclass(frozen=True)
class Selection:
    kind: str  # online | offline | multiple_online | unknown | unbound
    mc_name: str = ""
    reason: str = ""


class IdentityService:
    """Resolves (adapter_id, user_id) to roles and QQ<->MC bindings.

    Identity never comes from tool args. A QQ identity may bind several MC
    characters; an MC character is self-bound to at most one QQ identity.
    """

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

        self._mapping: dict[tuple[str, str], list[str]] = {}
        for item in config.bridge.mapping:
            adapter_id = str(item.get("adapter_id", "")).strip()
            user_id = str(item.get("user_id", "")).strip()
            mc_name = str(item.get("mc_name", "")).strip()
            if adapter_id and user_id and mc_name:
                self._append_name((adapter_id, user_id), mc_name)

        # online state: None = unknown (no trusted roster yet)
        self._online: set[str] | None = None
        self._last_login: dict[str, float] = {}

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
            items = data.get("mapping", [])
            if data.get("version") == 2 and isinstance(items, list):
                # version 2 overlay is the authoritative snapshot (keeps unbinds)
                self._mapping.clear()
            for item in items:
                if not isinstance(item, dict):
                    continue
                key = (str(item.get("adapter_id", "")), str(item.get("user_id", "")))
                if not all(key):
                    continue
                names: list[str] = []
                raw_names = item.get("mc_names")
                if isinstance(raw_names, list):
                    names.extend(str(n).strip() for n in raw_names if str(n).strip())
                elif item.get("mc_name"):
                    # legacy single-value overlay
                    names.append(str(item["mc_name"]).strip())
                if names:
                    self._mapping[key] = list(dict.fromkeys(names))
            last = data.get("last_login")
            if isinstance(last, dict):
                for name, ts in last.items():
                    try:
                        self._last_login[str(name).lower()] = float(ts)
                    except (TypeError, ValueError):
                        continue

    def _save_overlay(self) -> None:
        if not self.data_dir:
            return
        self.data_dir.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {
            "version": 2,
            "mapping": [
                {"adapter_id": a, "user_id": u, "mc_names": list(names)}
                for (a, u), names in sorted(self._mapping.items())
                if names
            ],
            "last_login": dict(sorted(self._last_login.items())),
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

    def _append_name(self, key: tuple[str, str], mc_name: str) -> None:
        names = self._mapping.setdefault(key, [])
        if mc_name not in names:
            names.append(mc_name)

    # ------------------------------------------------------------------ queries
    def bindings_for(self, adapter_id: str, user_id: str) -> list[str]:
        return list(self._mapping.get((adapter_id, user_id), []))

    def all_mc_names(self) -> list[str]:
        return [name for names in self._mapping.values() for name in names]

    def owner_of(self, mc_name: str) -> tuple[str, str] | None:
        target = mc_name.lower()
        for key, names in sorted(self._mapping.items()):
            if any(n.lower() == target for n in names):
                return key
        return None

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
                names = tuple(self.bindings_for(adapter_id, uid))
                if names:
                    return Actor(adapter_id, uid, "admin", admin.name, names[0], names)
                return Actor(adapter_id, uid, "admin", admin.name, admin.mc_name, (admin.mc_name,) if admin.mc_name else ())
        for uid in candidates:
            names = tuple(self.bindings_for(adapter_id, uid))
            if names:
                return Actor(adapter_id, uid, "member", nickname, names[0], names)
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
        out: list[dict[str, str]] = []
        for (a, u), names in sorted(self._mapping.items()):
            for mc in names:
                out.append({"adapter_id": a, "user_id": u, "mc_name": mc})
        return out

    # ------------------------------------------------------------------ online state
    def sync_online(self, players: Iterable[Any], now: float | None = None) -> None:
        """Replace online roster from a trusted status.get / players.list result."""

        stamp = time.time() if now is None else now
        roster: set[str] = set()
        for item in players or []:
            name = item.get("name", "") if isinstance(item, dict) else str(item)
            name = str(name or "").strip().lower()
            if name:
                roster.add(name)
        for name in roster:
            if name not in self._last_login:
                self._last_login[name] = stamp
        self._online = roster

    def mark_online_unknown(self) -> None:
        self._online = None

    def on_player_join(self, player_name: str, ts: float | None = None) -> None:
        name = str(player_name or "").strip().lower()
        if not name:
            return
        self._last_login[name] = time.time() if ts is None else float(ts)
        if self._online is not None:
            self._online.add(name)
        self._save_overlay()

    def on_player_leave(self, player_name: str) -> None:
        name = str(player_name or "").strip().lower()
        if not name:
            return
        if self._online is not None:
            self._online.discard(name)

    def online_state(self, player_name: str) -> bool | None:
        if self._online is None:
            return None
        return str(player_name or "").strip().lower() in self._online

    def _candidate_selection(self, adapter_id: str, user_id: str) -> tuple[str, str, str]:
        names = self.bindings_for(adapter_id, user_id)
        if not names:
            return "unbound", "", "该账号没有绑定 MC 角色"
        if self._online is None:
            return "unknown", "", "在线状态未知"
        online = [n for n in names if n.lower() in self._online]
        if len(online) == 1:
            return "online", online[0], ""
        if len(online) > 1:
            return "multiple_online", "", "多个绑定角色同时在线，无法确定操作对象"
        # all bound roles offline: most recent login among still-bound roles
        recorded = [(self._last_login.get(n.lower()), n) for n in names if n.lower() in self._last_login]
        if not recorded:
            return "offline", "", "全部离线且没有最近登录记录"
        recorded.sort(key=lambda item: (item[0], item[1]))
        return "offline", recorded[-1][1], "全部离线，按最近登录署名"

    def select_for_chat(self, adapter_id: str, user_id: str) -> Selection:
        kind, mc_name, reason = self._candidate_selection(adapter_id, user_id)
        return Selection(kind, mc_name, reason)

    def select_for_operation(self, adapter_id: str, user_id: str) -> Selection:
        kind, mc_name, reason = self._candidate_selection(adapter_id, user_id)
        if kind == "online":
            return Selection(kind, mc_name, reason)
        if kind == "unbound":
            return Selection(kind, "", reason)
        if kind == "unknown":
            return Selection(kind, "", reason)
        if kind == "multiple_online":
            return Selection(kind, "", reason)
        return Selection("offline", "", reason)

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
        """Admin manual binding: authoritative assignment for this QQ identity."""

        mc_name = mc_name.strip()
        if not mc_name:
            raise ValueError("mc_name 不能为空")
        key = (adapter_id, user_id)
        self._mapping[key] = [mc_name]
        self._pending.pop(key, None)
        self._save_overlay()
        self._save_pending()

    def self_bind(self, adapter_id: str, user_id: str, mc_name: str) -> BindOutcome:
        """G02c self-service binding: additive, never overwrites another QQ."""

        name = str(mc_name or "").strip()
        if not MC_NAME_RE.match(name):
            return BindOutcome("invalid", "MC 玩家名只能是 1–16 位字母、数字或下划线")
        key = (adapter_id, str(user_id or "").strip())
        if not key[0] or not key[1]:
            return BindOutcome("invalid", "缺少绑定身份")
        owner = self.owner_of(name)
        if owner == key:
            return BindOutcome("exists", f"该角色已绑定：{name}", name)
        if owner is not None and owner[0] == key[0]:
            return BindOutcome("conflict", "该角色已关联其他账号，请联系服主处理")
        self._append_name(key, name)
        self._pending.pop(key, None)
        self._save_overlay()
        self._save_pending()
        return BindOutcome("created", f"已绑定：{name}", name)

    def resolve_qq_key(self, raw_qq: str, adapter_id: str = "") -> tuple[str, str] | None:
        """Resolve a QQ-side identity key for the MC one-end binding command."""

        qq = str(raw_qq or "").strip()
        if not qq:
            return None
        ops = list(self.config.adapters.ops)
        for uid in [adapter_id] if adapter_id else ops:
            if uid and self._key_exists_in_adapter(uid, qq):
                return (uid, qq)
        # also look across configured adapters for an existing identity
        for key in list(self._mapping.keys()) + list(self._admins_by_identity.keys()):
            if key[1] == qq and (not self.config.adapters.ops or key[0] in self.config.adapters.ops):
                return key
        target_adapter = adapter_id or (ops[0] if len(ops) == 1 else "")
        if not target_adapter:
            return None
        return (target_adapter, qq)

    def _key_exists_in_adapter(self, adapter_id: str, user_id: str) -> bool:
        return (adapter_id, user_id) in self._mapping or (adapter_id, user_id) in self._admins_by_identity

    def self_bind_from_mc(self, raw_qq: str, mc_name: str) -> BindOutcome:
        key = self.resolve_qq_key(raw_qq)
        if key is None:
            return BindOutcome("invalid", "绑定格式错误或无法确定 QQ 适配器")
        if not str(raw_qq).strip().isdigit():
            return BindOutcome("invalid", "QQ 号格式错误")
        return self.self_bind(key[0], key[1], mc_name)

    def unbind(self, adapter_id: str, user_id: str, mc_name: str | None = None) -> bool:
        key = (adapter_id, user_id)
        names = self._mapping.get(key)
        if not names:
            return False
        if mc_name is None:
            changed = bool(names)
            self._mapping.pop(key, None)
        else:
            target = mc_name.strip().lower()
            remaining = [n for n in names if n.lower() != target]
            changed = len(remaining) != len(names)
            if not changed:
                return False
            if remaining:
                self._mapping[key] = remaining
            else:
                self._mapping.pop(key, None)
        if changed:
            self._save_overlay()
        return changed


def _atomic_write(path: Path, payload: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
