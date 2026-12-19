"""Optional adapter for ``astrbot_plugin_unified_id`` (G02c/G02d).

Only the public ``api.to_uid`` / ``api.to_raw`` functions are used. When the
plugin is absent or not loaded, callers fall back to raw platform ids (same
behaviour as before). QQ id conversion never proves MC ownership.
"""

from __future__ import annotations

import importlib
from typing import Any


class UnifiedIdApi:
    """Thin wrapper around the optional plugin module (keeps call sites testable)."""

    def __init__(self, module: Any):
        self._module = module

    def is_loaded(self) -> bool:
        try:
            return bool(self._module.is_loaded())
        except Exception:  # noqa: BLE001
            return False

    def to_uid(
        self,
        platform_id: str,
        session_id: str,
        raw_id: str,
        extra_ids: tuple[str, ...] = (),
        nickname: str = "",
    ) -> str | None:
        try:
            result = self._module.to_uid(
                platform_id=platform_id,
                session_id=session_id,
                raw_id=raw_id,
                extra_ids=tuple(extra_ids),
                nickname=nickname,
            )
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(result, tuple) or not result:
            return None
        uid = str(result[0] or "").strip()
        return uid or None

    def to_raw(
        self,
        uid: str,
        platform_id: str | None = None,
        session_id: str | None = None,
    ) -> str | None:
        try:
            value = self._module.to_raw(uid, platform_id=platform_id, session_id=session_id)
        except Exception:  # noqa: BLE001
            return None
        return str(value).strip() or None if value else None


def load_unified_api() -> UnifiedIdApi | None:
    """Import the installed plugin API; return None when unavailable/unloaded."""

    for module_name in (
        "data.plugins.astrbot_plugin_unified_id.api",
        "astrbot_plugin_unified_id.api",
    ):
        try:
            module = importlib.import_module(module_name)
        except Exception:  # noqa: BLE001
            continue
        api = UnifiedIdApi(module)
        if api.is_loaded():
            return api
        return None
    return None
