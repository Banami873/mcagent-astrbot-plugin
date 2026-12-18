"""Simple spacing-based rate limiter (one token, refill by interval)."""

from __future__ import annotations

import time
from typing import Callable


class RateLimiter:
    def __init__(self, rate_per_second: float, clock: Callable[[], float] = time.monotonic):
        if rate_per_second <= 0:
            raise ValueError("rate_per_second must be positive")
        self.interval = 1.0 / float(rate_per_second)
        self.clock = clock
        self._last = float("-inf")

    def allow(self) -> bool:
        now = self.clock()
        if now - self._last >= self.interval:
            self._last = now
            return True
        return False
