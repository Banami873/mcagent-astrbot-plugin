"""Model usage metering and autonomous daily budget (G09 / G10).

Three categories are accounted separately: ``autonomous``, ``user`` and
``engineering``. Only ``autonomous`` is capped by the daily budget (default
500000 tokens, reset at Asia/Shanghai midnight). Every call reserves its full
input (system prompt, history, tool descriptions, vision, other input) plus the
maximum output before it starts; settlement refunds the unused difference.
Unknown usage keeps the reservation until resolved.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable

from .state import StateStore

CATEGORIES = ("autonomous", "user", "engineering")
_BEIJING = timezone(timedelta(hours=8))
DEFAULT_DAILY_TOKENS = 500000


class BudgetExhausted(Exception):
    """Raised when an autonomous reservation would exceed the daily limit."""


@dataclass(frozen=True)
class Reservation:
    call_id: str
    category: str
    day: str
    reserved: int


@dataclass(frozen=True)
class CallRecord:
    call_id: str
    category: str
    day: str
    reserved: int
    status: str
    actual_input: int | None
    actual_output: int | None


def beijing_day(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=_BEIJING).strftime("%Y-%m-%d")


def beijing_today(ts: float | None = None) -> str:
    return beijing_day(time.time() if ts is None else ts)


class BudgetManager:
    def __init__(
        self,
        state: StateStore,
        daily_limit: int = DEFAULT_DAILY_TOKENS,
        clock: Callable[[], float] = time.time,
    ):
        if not isinstance(daily_limit, int) or daily_limit < 0:
            raise ValueError("daily_limit must be a non-negative integer")
        self.state = state
        self.daily_limit = daily_limit
        self.clock = clock

    # ------------------------------------------------------------------ internals
    def _spent(self, conn, day: str, category: str) -> int:
        row = conn.execute(
            """
            SELECT COALESCE(SUM(CASE WHEN actual_input IS NOT NULL OR actual_output IS NOT NULL
                                     THEN COALESCE(actual_input, 0) + COALESCE(actual_output, 0)
                                     ELSE reserved END), 0) AS total
            FROM usage WHERE day=? AND category=?
            """,
            (day, category),
        ).fetchone()
        return int(row[0] or 0)

    # ------------------------------------------------------------------ queries
    def remaining(self, category: str = "autonomous", now: float | None = None) -> int | None:
        if category not in CATEGORIES:
            raise ValueError(f"unknown category: {category}")
        if category != "autonomous":
            return None  # uncapped, accounted separately
        day = beijing_today(self.clock() if now is None else now)
        with self.state.transaction() as conn:
            spent = self._spent(conn, day, category)
        return self.daily_limit - spent

    def remaining_ratio(self, now: float | None = None) -> float:
        rem = self.remaining("autonomous", now)
        if rem is None or self.daily_limit <= 0:
            return 0.0
        return max(0.0, min(1.0, rem / self.daily_limit))

    def record(self, call_id: str) -> CallRecord | None:
        rows = self.state.query(
            "SELECT call_id, category, day, reserved, status, actual_input, actual_output FROM usage WHERE call_id=?",
            (call_id,),
        )
        if not rows:
            return None
        row = rows[0]
        return CallRecord(
            call_id=row["call_id"],
            category=row["category"],
            day=row["day"],
            reserved=int(row["reserved"]),
            status=row["status"],
            actual_input=row["actual_input"],
            actual_output=row["actual_output"],
        )

    def daily_usage(self, now: float | None = None, day: str | None = None) -> dict[str, int]:
        target = day or beijing_today(self.clock() if now is None else now)
        out = {category: 0 for category in CATEGORIES}
        with self.state.transaction() as conn:
            for category in CATEGORIES:
                out[category] = self._spent(conn, target, category)
        return out

    # ------------------------------------------------------------------ bookkeeping
    def reserve(
        self,
        call_id: str,
        category: str = "autonomous",
        *,
        system_tokens: int = 0,
        other_input_tokens: int = 0,
        history_tokens: int = 0,
        tools_tokens: int = 0,
        vision_tokens: int = 0,
        max_output_tokens: int = 0,
        now: float | None = None,
    ) -> Reservation:
        if category not in CATEGORIES:
            raise ValueError(f"unknown category: {category}")
        parts = [system_tokens, other_input_tokens, history_tokens, tools_tokens, vision_tokens, max_output_tokens]
        if any(not isinstance(p, int) or p < 0 for p in parts):
            raise ValueError("token counts must be non-negative integers")
        total = sum(parts)
        stamp = self.clock() if now is None else now
        day = beijing_day(stamp)
        with self.state.transaction() as conn:
            existing = conn.execute(
                "SELECT call_id, category, day, reserved FROM usage WHERE call_id=?", (call_id,)
            ).fetchone()
            if existing is not None:
                if existing["category"] != category:
                    raise ValueError("call_id already used for another category")
                # idempotent duplicate reservation request returns existing record
                return Reservation(existing["call_id"], existing["category"], existing["day"], int(existing["reserved"]))
            if category == "autonomous":
                spent = self._spent(conn, day, category)
                if spent + total > self.daily_limit:
                    raise BudgetExhausted(
                        f"autonomous budget exhausted: remaining={self.daily_limit - spent} need={total}"
                    )
            conn.execute(
                """
                INSERT INTO usage(call_id, day, category, system_tokens, other_input_tokens, history_tokens,
                                  tools_tokens, vision_tokens, max_output_tokens, reserved, status,
                                  created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'reserved', ?, ?)
                """,
                (
                    call_id, day, category, system_tokens, other_input_tokens, history_tokens,
                    tools_tokens, vision_tokens, max_output_tokens, total, stamp, stamp,
                ),
            )
        return Reservation(call_id, category, day, total)

    def _finish(self, call_id: str, actual_input: int | None, actual_output: int | None, status: str) -> None:
        now = self.clock()
        with self.state.transaction() as conn:
            cur = conn.execute(
                "UPDATE usage SET actual_input=?, actual_output=?, status=?, updated_at=? WHERE call_id=?",
                (actual_input, actual_output, status, now, call_id),
            )
            if cur.rowcount == 0:
                raise KeyError(f"unknown call_id: {call_id}")

    def settle(self, call_id: str, actual_input_tokens: int, actual_output_tokens: int) -> None:
        if actual_input_tokens < 0 or actual_output_tokens < 0:
            raise ValueError("actual usage must be non-negative")
        self._finish(call_id, int(actual_input_tokens), int(actual_output_tokens), "settled")

    def settle_unknown(self, call_id: str) -> None:
        self._finish(call_id, None, None, "unknown")

    def resolve_unknown(self, call_id: str, actual_total_tokens: int) -> None:
        if actual_total_tokens < 0:
            raise ValueError("actual usage must be non-negative")
        self._finish(call_id, int(actual_total_tokens), 0, "settled")
