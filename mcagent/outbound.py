"""出站消息合并、限段与最小间隔限速（纯逻辑，不依赖 AstrBot，可直接单测）。"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Iterable

from .defaults import DEFAULTS


@dataclass(frozen=True)
class OutboundConfig:
    """出站消息策略。默认值来自 ``config_defaults.json``，与 schema 的 outbound 分组保持一致。"""

    enabled: bool = DEFAULTS["outbound"]["enabled"]
    max_segments_per_turn: int = DEFAULTS["outbound"]["max_segments_per_turn"]
    max_chars_per_message: int = DEFAULTS["outbound"]["max_chars_per_message"]
    min_interval_seconds: float = DEFAULTS["outbound"]["min_interval_seconds"]
    coalesce_window_seconds: float = DEFAULTS["outbound"]["coalesce_window_seconds"]


def merge_segments(
    texts: Iterable[Any],
    *,
    max_segments: int,
    max_chars: int,
    separator: str = "\n",
) -> list[str]:
    """把一次出站的多段文本合并成受限段数、受限单条字数的若干段。

    * 空文本忽略；
    * 合并后不超过单条上限时只返回一段；
    * 超过单条上限时按上限切分，最多 ``max_segments`` 段，超出部分截断丢弃。
    """

    cleaned = [str(item).strip() for item in texts if str(item or "").strip()]
    if not cleaned:
        return []
    limit_segments = max(1, int(max_segments))
    limit_chars = max(1, int(max_chars))
    merged = separator.join(cleaned)
    if len(merged) <= limit_chars:
        return [merged]
    segments: list[str] = []
    remaining = merged
    while remaining and len(segments) < limit_segments:
        segments.append(remaining[:limit_chars])
        remaining = remaining[limit_chars:]
    return segments


class MinIntervalLimiter:
    """保证相邻两次发送之间至少间隔 ``interval_seconds``。"""

    def __init__(
        self,
        interval_seconds: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        self.interval = max(0.0, float(interval_seconds))
        self._clock = clock
        self._sleep = sleep
        self._next_at = 0.0

    async def wait(self) -> float:
        if self.interval <= 0:
            return 0.0
        now = self._clock()
        delay = self._next_at - now
        if delay > 0:
            await self._sleep(delay)
            now = max(self._clock(), self._next_at)
        self._next_at = now + self.interval
        return max(0.0, delay)


class OutboundCoalescer:
    """按 key（会话/回合）缓存出站文本，合并发送并限制每回合段数与发送间隔。"""

    def __init__(
        self,
        config: OutboundConfig,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        self.config = config
        self._clock = clock
        self._sleep = sleep
        self._limiter = MinIntervalLimiter(config.min_interval_seconds, clock=clock, sleep=sleep)
        self._pending: dict[str, list[str]] = {}
        self._sent_in_turn: dict[str, int] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    @property
    def enabled(self) -> bool:
        return bool(self.config.enabled)

    def add(self, key: str, text: Any) -> bool:
        body = str(text or "").strip()
        if not body:
            return False
        self._pending.setdefault(key, []).append(body)
        return True

    def pending_keys(self) -> list[str]:
        return [key for key, items in self._pending.items() if items]

    def has_pending(self, key: str | None = None) -> bool:
        if key is not None:
            return bool(self._pending.get(key))
        return any(self._pending.values())

    def drain(self, key: str) -> list[str]:
        texts = self._pending.pop(key, [])
        if not texts:
            return []
        if not self.enabled:
            return ["\n".join(texts)]
        remaining = max(
            0, int(self.config.max_segments_per_turn) - int(self._sent_in_turn.get(key, 0))
        )
        if remaining <= 0:
            return []
        return merge_segments(
            texts,
            max_segments=remaining,
            max_chars=self.config.max_chars_per_message,
        )

    def reset_turn(self, key: str | None = None) -> None:
        if key is None:
            self._sent_in_turn.clear()
        else:
            self._sent_in_turn.pop(key, None)

    async def flush(self, key: str, send: Callable[[str], Awaitable[Any]]) -> list[Any]:
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            segments = self.drain(key)
            results: list[Any] = []
            for segment in segments:
                await self._limiter.wait()
                results.append(await send(segment))
                self._sent_in_turn[key] = self._sent_in_turn.get(key, 0) + 1
            return results

    async def send_text(self, text: Any, send: Callable[[str], Awaitable[Any]]) -> list[Any]:
        """单条直发路径：启用时按单条上限截断并限速，禁用时原样直通。"""

        body = str(text or "").strip()
        if not body:
            return []
        if not self.enabled:
            return [await send(str(text))]
        segments = merge_segments(
            [body],
            max_segments=self.config.max_segments_per_turn,
            max_chars=self.config.max_chars_per_message,
        )
        results: list[Any] = []
        for segment in segments:
            await self._limiter.wait()
            results.append(await send(segment))
        return results
