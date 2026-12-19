from datetime import datetime, timezone, timedelta

import pytest

from mcagent.budget import BudgetExhausted, BudgetManager, beijing_today
from mcagent.state import StateStore


class FakeClock:
    def __init__(self, ts):
        self.now = ts

    def __call__(self):
        return self.now


def ts_beijing(year, month, day, hour, minute, second):
    # Beijing = UTC+8
    return datetime(year, month, day, hour, minute, second, tzinfo=timezone(timedelta(hours=8))).timestamp()


def make(tmp_path, limit=None, clock=None):
    state = StateStore(tmp_path / "mono-a.sqlite3")
    kwargs = {"clock": clock} if clock else {}
    if limit is not None:
        kwargs["daily_limit"] = limit
    return state, BudgetManager(state, **kwargs)


def test_default_daily_limit_and_override(tmp_path):
    clock = FakeClock(ts_beijing(2026, 12, 19, 12, 0, 0))
    state, mgr = make(tmp_path, clock=clock)
    assert mgr.daily_limit == 500000
    assert mgr.remaining("autonomous") == 500000
    state.close()
    state2, mgr2 = make(tmp_path, limit=120000, clock=clock)
    assert mgr2.remaining("autonomous") == 120000
    state2.close()


def test_beijing_midnight_reset_once_and_restart_safe(tmp_path):
    t = ts_beijing(2026, 12, 19, 23, 59, 59)
    clock = FakeClock(t)
    state, mgr = make(tmp_path, limit=10000, clock=clock)
    r = mgr.reserve("call-1", system_tokens=100, max_output_tokens=50)
    mgr.settle("call-1", actual_input_tokens=100, actual_output_tokens=20)
    assert mgr.remaining("autonomous") == 10000 - 120
    assert beijing_today(t) == "2026-12-19"

    # restart before midnight: same day, no extra grant
    state.close()
    state, mgr = make(tmp_path, limit=10000, clock=clock)
    assert mgr.remaining("autonomous") == 10000 - 120
    state.close()

    # one second later: new day, full reset exactly once
    clock.now = ts_beijing(2026, 12, 20, 0, 0, 0)
    state, mgr = make(tmp_path, limit=10000, clock=clock)
    assert mgr.remaining("autonomous") == 10000
    state.close()
    state, mgr = make(tmp_path, limit=10000, clock=clock)
    assert mgr.remaining("autonomous") == 10000
    state.close()


def test_reserve_boundary_and_unknown_usage(tmp_path):
    clock = FakeClock(ts_beijing(2026, 12, 19, 12, 0, 0))
    state, mgr = make(tmp_path, limit=2000, clock=clock)
    # 1500 system + 300 other + 201 max output = 2001 > 2000 -> refused
    with pytest.raises(BudgetExhausted):
        mgr.reserve("too-big", system_tokens=1500, other_input_tokens=300, max_output_tokens=201)
    assert mgr.remaining("autonomous") == 2000
    # max output 200 -> exactly 2000 allowed once
    r = mgr.reserve("ok", system_tokens=1500, other_input_tokens=300, max_output_tokens=200)
    assert r.reserved == 2000
    assert mgr.remaining("autonomous") == 0
    with pytest.raises(BudgetExhausted):
        mgr.reserve("after", system_tokens=1, max_output_tokens=1)
    # unknown usage keeps reservation (cannot reuse)
    mgr.settle_unknown("ok")
    assert mgr.remaining("autonomous") == 0
    with pytest.raises(BudgetExhausted):
        mgr.reserve("after-unknown", system_tokens=1, max_output_tokens=1)
    # later resolved with actual total 1900 -> 100 remains
    mgr.resolve_unknown("ok", actual_total_tokens=1900)
    assert mgr.remaining("autonomous") == 100


def test_concurrent_reservations_cannot_double_spend(tmp_path):
    clock = FakeClock(ts_beijing(2026, 12, 19, 12, 0, 0))
    state, mgr = make(tmp_path, limit=1000, clock=clock)
    assert mgr.reserve("a", system_tokens=600, max_output_tokens=0).reserved == 600
    with pytest.raises(BudgetExhausted):
        mgr.reserve("b", system_tokens=600, max_output_tokens=0)
    assert mgr.reserve("c", history_tokens=300, vision_tokens=100, tools_tokens=0, max_output_tokens=0).reserved == 400
    # duplicate call id is idempotent, not a second reservation
    dup = mgr.reserve("c", history_tokens=1, max_output_tokens=0)
    assert dup.reserved == 400
    assert mgr.remaining("autonomous") == 0


def test_categories_are_separate(tmp_path):
    clock = FakeClock(ts_beijing(2026, 12, 19, 12, 0, 0))
    state, mgr = make(tmp_path, limit=1000, clock=clock)
    mgr.reserve("auto", category="autonomous", system_tokens=1000, max_output_tokens=0)
    assert mgr.remaining("autonomous") == 0
    # user and engineering calls are not blocked by autonomous exhaustion
    r_user = mgr.reserve("u1", category="user", system_tokens=5000, max_output_tokens=500)
    r_eng = mgr.reserve("e1", category="engineering", system_tokens=8000, max_output_tokens=800)
    assert r_user.reserved == 5500 and r_eng.reserved == 8800
    mgr.settle("u1", actual_input_tokens=120, actual_output_tokens=30)
    # records stay separate
    assert mgr.remaining("autonomous") == 0
    usage = mgr.daily_usage()
    assert usage["autonomous"] == 1000 and usage["user"] == 150 and usage["engineering"] == 8800
    # call ids unique per category / no rename trick
    assert mgr.record("auto").category == "autonomous"
    with pytest.raises(ValueError):
        mgr.reserve("auto", category="user", system_tokens=1, max_output_tokens=1)
