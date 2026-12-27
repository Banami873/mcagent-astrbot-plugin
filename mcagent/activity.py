"""Recent world activity digest: game events kept for the next model turn."""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

ACTIVITY_CAPACITY = 12
ACTIVITY_TEXT_LIMIT = 120

_BEIJING = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class ActivityItem:
    ts: float
    text: str


def _clean(text: object) -> str:
    return " ".join(str(text or "").split())


def join_text(player: str) -> str:
    return f"玩家 {_clean(player)} 进入了服务器"


def leave_text(player: str) -> str:
    return f"玩家 {_clean(player)} 离开了服务器"


def death_text(player: str, message: object = "") -> str:
    name = _clean(player)
    detail = _clean(message)
    return f"玩家 {name} 死了：{detail}" if detail else f"玩家 {name} 死了"


def chat_text(player: str, text: object) -> str:
    return f"玩家 {_clean(player)} 说：{_clean(text)}"


def self_death_text(message: object = "") -> str:
    detail = _clean(message)
    return f"你刚才死了：{detail}。" if detail else "你刚才死了。"


class ActivityLog:
    def __init__(self, capacity: int = ACTIVITY_CAPACITY):
        self.capacity = max(1, int(capacity))
        self._items: deque[ActivityItem] = deque(maxlen=self.capacity)

    def add(self, text: object, *, now: float | None = None) -> None:
        body = _clean(text)
        if not body:
            return
        if len(body) > ACTIVITY_TEXT_LIMIT:
            body = body[: ACTIVITY_TEXT_LIMIT - 1] + "…"
        self._items.append(ActivityItem(time.time() if now is None else float(now), body))

    def __len__(self) -> int:
        return len(self._items)

    def render(self, *, drain: bool = False) -> str:
        items = list(self._items)
        if not items:
            return ""
        if drain:
            self._items.clear()
        return "\n".join(
            f"{datetime.fromtimestamp(item.ts, tz=_BEIJING).strftime('%H:%M')} {item.text}"
            for item in items
        )
