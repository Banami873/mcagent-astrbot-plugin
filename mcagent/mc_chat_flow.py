"""MC 公屏回合窗口与回合状态辅助（自 main.py 拆出，行为不变）。"""

from __future__ import annotations

import time
from typing import Any


def _mc_chat_window_audit(
    plugin: Any, action: str, player: str, reason: str, remaining: float
) -> None:
    audit = getattr(plugin, "audit", None)
    if audit is None:
        return
    try:
        audit.write(
            {
                "kind": "mc_chat.window",
                "action": action,
                "reason": reason,
                "player": str(player or "")[:16],
                "remaining": round(max(0.0, float(remaining)), 1),
            }
        )
    except Exception:  # noqa: BLE001
        pass


def _mc_chat_window_close(plugin: Any, reason: str, now: float) -> None:
    player = str(getattr(plugin, "_mc_chat_window_player", "") or "")
    if not player:
        return
    try:
        until = float(getattr(plugin, "_mc_chat_window_until", 0.0) or 0.0)
    except (TypeError, ValueError):
        until = 0.0
    remaining = max(0.0, until - now)
    try:
        plugin._mc_chat_window_player = ""
        plugin._mc_chat_window_until = 0.0
    except Exception:  # noqa: BLE001
        pass
    _mc_chat_window_audit(plugin, "close", player, reason, remaining)


def _mc_chat_window_expire(plugin: Any, now: float | None = None) -> bool:
    now = time.monotonic() if now is None else float(now)
    player = str(getattr(plugin, "_mc_chat_window_player", "") or "")
    if not player:
        return False
    try:
        until = float(getattr(plugin, "_mc_chat_window_until", 0.0) or 0.0)
    except (TypeError, ValueError):
        return False
    if until <= 0 or now < until:
        return False
    _mc_chat_window_close(plugin, "timeout", now)
    return True


def _turn_active(plugin: Any) -> bool:
    fn = getattr(plugin, "_mc_turn_active", None)
    if callable(fn):
        return bool(fn())
    return bool(getattr(plugin, "_mc_turn_busy", False))


def _begin_turn(plugin: Any) -> None:
    fn = getattr(plugin, "_begin_mc_turn", None)
    if callable(fn):
        fn()


def _end_turn(plugin: Any) -> None:
    fn = getattr(plugin, "_end_mc_turn", None)
    if callable(fn):
        fn()
