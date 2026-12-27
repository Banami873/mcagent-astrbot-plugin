import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from mcagent.autonomy import (
    ACTION_ABANDON,
    ACTION_GO_PLACE,
    ACTION_SAY,
    ACTION_SILENT,
    ACTION_TASK,
    SILENT_TOKEN,
    TRIGGER_IDLE,
    TRIGGER_TASK_FINISHED,
    AutonomyRunner,
    AutonomyState,
    ModelReply,
    TurnInputs,
    build_turn_context,
    check_trigger,
    parse_decision,
    real_players_online,
    reserve_turn_budget,
    settle_turn_budget,
)
from mcagent.budget import BudgetManager
from mcagent.config import AutonomyConfig, ConfigError, load_config
from mcagent.state import StateStore
from tests.conftest import make_raw

NOW = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone(timedelta(hours=8))).timestamp()


class FakeClock:
    def __init__(self, ts=NOW):
        self.now = ts

    def __call__(self):
        return self.now


def make_budget(tmp_path, limit=10000, clock=None):
    state = StateStore(tmp_path / "mono-a.sqlite3")
    kwargs = {"clock": clock} if clock else {}
    return state, BudgetManager(state, daily_limit=limit, **kwargs)


def base_inputs(**overrides):
    data = {
        "character_status": {"state": "connected", "self": {"x": 1, "y": 70, "z": 2, "health": 20, "food": 18}},
        "players": [{"name": "Alex", "is_bot": False}],
        "allowed_tasks": ["woodcut.gather"],
        "registered_tasks": ["woodcut.gather", "farm.harvest"],
        "places": [{"name": "松林站", "x": 10, "y": 70, "z": 0, "range": 2, "stay_seconds": 10}],
    }
    data.update(overrides)
    return TurnInputs(**data)


# ------------------------------------------------------------------ config
def test_autonomy_config_defaults_and_parse():
    cfg = load_config(make_raw(), env={})
    assert cfg.autonomy.enabled is False
    assert cfg.autonomy.require_players is True
    assert cfg.autonomy.idle_minutes == 10
    assert cfg.autonomy.allowed_tasks == []
    assert cfg.autonomy.speak_mc is True
    assert cfg.autonomy.speak_qq is False

    cfg = load_config(
        make_raw(
            autonomy={
                "enabled": True,
                "require_players": False,
                "idle_minutes": 5,
                "allowed_tasks": ["woodcut.gather", "farm.harvest"],
                "speak_mc": False,
                "speak_qq": True,
            }
        ),
        env={},
    )
    assert cfg.autonomy.enabled is True
    assert cfg.autonomy.require_players is False
    assert cfg.autonomy.idle_minutes == 5
    assert cfg.autonomy.allowed_tasks == ["woodcut.gather", "farm.harvest"]
    assert cfg.autonomy.speak_mc is False
    assert cfg.autonomy.speak_qq is True


def test_autonomy_schema_defaults_match_config():
    schema = json.loads((Path(__file__).resolve().parents[1] / "_conf_schema.json").read_text(encoding="utf-8"))
    section = schema["autonomy"]["items"]
    assert section["enabled"]["default"] is False
    assert section["require_players"]["default"] is True
    assert section["idle_minutes"]["default"] == 10
    assert section["allowed_tasks"]["default"] == []
    assert section["speak_mc"]["default"] is True
    assert section["speak_qq"]["default"] is False


@pytest.mark.parametrize("value", [0, 1441, -3])
def test_autonomy_idle_minutes_bounds(value):
    with pytest.raises(ConfigError, match="idle_minutes"):
        load_config(make_raw(autonomy={"idle_minutes": value}), env={})


def test_autonomy_allowed_tasks_must_be_string_list():
    with pytest.raises(ConfigError, match="allowed_tasks"):
        load_config(make_raw(autonomy={"allowed_tasks": [1, 2]}), env={})
    with pytest.raises(ConfigError, match="allowed_tasks"):
        load_config(make_raw(autonomy={"allowed_tasks": {"a": 1}}), env={})
    cfg = load_config(make_raw(autonomy={"allowed_tasks": "woodcut.gather,farm.harvest"}), env={})
    assert cfg.autonomy.allowed_tasks == ["woodcut.gather", "farm.harvest"]


# ------------------------------------------------------------------ trigger
def test_trigger_conditions_each_branch(tmp_path):
    state, budget = make_budget(tmp_path, clock=FakeClock())
    enabled = AutonomyConfig(enabled=True, require_players=True, idle_minutes=10)
    players = [{"name": "Alex", "is_bot": False}]
    status = {"state": "connected"}

    ok = check_trigger(enabled, character=status, budget=budget, now=NOW, players=players)
    assert ok.ok and ok.code == "ok"

    assert check_trigger(AutonomyConfig(enabled=False), character=status, budget=budget, now=NOW,
                         players=players).code == "disabled"
    assert check_trigger(enabled, character="manual_exit", budget=budget, now=NOW,
                         players=players).code == "character_offline"
    assert check_trigger(enabled, character={"state": "disconnected"}, budget=budget, now=NOW,
                         players=players).code == "character_offline"
    assert check_trigger(enabled, character=status, budget=budget, now=NOW, players=players,
                         current_task={"task_id": "t1", "source": "user"}).code == "user_task_active"
    assert check_trigger(enabled, character=status, budget=budget, now=NOW, players=players,
                         current_task={"task_id": "t1", "source": "autonomous"}).ok
    assert check_trigger(enabled, character=status, budget=budget, now=NOW,
                         players=[{"name": "mono", "is_bot": True}]).code == "no_players"
    assert check_trigger(enabled, character=status, budget=budget, now=NOW,
                         players=[{"name": "mono", "is_bot": False}], self_names=("mono",)).code == "no_players"
    assert check_trigger(AutonomyConfig(enabled=True, require_players=False), character=status,
                         budget=budget, now=NOW, players=[]).ok
    assert check_trigger(enabled, character=status, budget=budget, now=NOW, players=players,
                         last_turn_at=NOW - 9 * 60).code == "idle_not_reached"
    assert check_trigger(enabled, character=status, budget=budget, now=NOW, players=players,
                         last_turn_at=NOW - 10 * 60).ok
    assert check_trigger(enabled, character=status, budget=budget, now=NOW, players=players,
                         last_turn_at=NOW + 60).code == "idle_not_reached"
    state.close()

    state2, empty_budget = make_budget(tmp_path / "empty", limit=0, clock=FakeClock())
    assert check_trigger(enabled, character=status, budget=empty_budget, now=NOW,
                         players=players).code == "budget_exhausted"
    state2.close()


def test_real_players_excludes_bots_and_self():
    players = [
        {"name": "mono", "is_bot": True},
        {"name": "Alex", "is_bot": False},
        {"name": "Steve", "is_bot": False},
        {"name": "Offline", "is_bot": False, "online": False},
    ]
    assert real_players_online(players, self_names=("Steve",)) == ["Alex"]


# ------------------------------------------------------------------ decision parsing
def test_parse_decision_whitelist_registered_and_places():
    allowed = ["woodcut.gather", "mining.dig"]
    registered = ["woodcut.gather", "farm.harvest"]
    places = ["松林站"]

    d = parse_decision("TASK woodcut.gather {\"count\": 2}", allowed_tasks=allowed,
                       registered_tasks=registered, places=places)
    assert d.ok and d.action == ACTION_TASK and d.task == "woodcut.gather" and d.params == {"count": 2}

    d = parse_decision("TASK woodcut.gather", allowed_tasks=allowed, registered_tasks=registered)
    assert d.ok and d.params == {}

    d = parse_decision("TASK farm.harvest {}", allowed_tasks=allowed, registered_tasks=registered)
    assert d.action == ACTION_ABANDON and "白名单" in d.reason

    d = parse_decision("TASK mining.dig {}", allowed_tasks=allowed, registered_tasks=registered)
    assert d.action == ACTION_ABANDON and "已注册" in d.reason

    d = parse_decision("TASK woodcut.gather {\"x\": 1, \"y\": 2, \"z\": 3}", allowed_tasks=allowed,
                       registered_tasks=registered)
    assert d.action == ACTION_ABANDON and "坐标" in d.reason

    d = parse_decision("TASK woodcut.gather not-json", allowed_tasks=allowed, registered_tasks=registered)
    assert d.action == ACTION_ABANDON

    d = parse_decision("GO 松林站", allowed_tasks=[], registered_tasks=[], places=places)
    assert d.ok and d.action == ACTION_GO_PLACE and d.place == "松林站"

    d = parse_decision("GO 未登记地点", places=places)
    assert d.action == ACTION_ABANDON

    d = parse_decision("SAY 大家晚上好", places=places)
    assert d.ok and d.action == ACTION_SAY and d.text == "大家晚上好"

    assert parse_decision(SILENT_TOKEN).action == ACTION_SILENT
    assert parse_decision("`[SILENT]`").action == ACTION_SILENT
    assert parse_decision("").action == ACTION_ABANDON
    assert parse_decision("我想想，还是先看看情况").action == ACTION_ABANDON

    fenced = "```\nTASK woodcut.gather {\"count\": 1}\n```"
    d = parse_decision(fenced, allowed_tasks=allowed, registered_tasks=registered)
    assert d.ok and d.action == ACTION_TASK


# ------------------------------------------------------------------ context
def test_build_turn_context_sections_and_instructions():
    snapshot = (
        "【统一接地快照（插件自动提供，每轮更新，不是用户说的话）】\n"
        "【角色自身】\n- 在线状态：在线\n- 位置：(1.5, 70.0, 2.0)\n"
        "【周围】\n- 已登记地点：\n  - 松林站：(10, 70, 0) 维度 minecraft:overworld 半径 2 停留 10 秒 来源 手工登记"
    )
    text = build_turn_context(
        snapshot=snapshot,
        players=[{"name": "mono", "is_bot": True}, {"name": "Alex", "is_bot": False}],
        allowed_tasks=["woodcut.gather"],
        task_catalog_text="- woodcut.gather（砍树）参数：count:int（可选）",
        recent_task={"task_id": "char-task-1", "task_name": "woodcut.gather", "status": "failed", "reason": "缺料"},
        trigger=TRIGGER_TASK_FINISHED,
        now=NOW,
    )
    assert "【统一接地快照" in text
    assert "在线状态：在线" in text
    assert "位置：(1.5, 70.0, 2.0)" in text
    assert "Alex" in text and "真人玩家" in text
    assert "任务号：char-task-1" in text and "缺料" in text
    assert "woodcut.gather" in text
    assert "松林站" in text
    assert "2026-12-26 12:00:00" in text and "北京时间" in text
    assert "一个任务刚刚结束" in text
    assert SILENT_TOKEN in text
    assert "TASK" in text and "GO" in text and "SAY" in text
    assert "一次只能做一件事" in text
    assert "【角色状态】" not in text and "【最近游戏动态】" not in text and "【已登记地点】" not in text

    empty = build_turn_context(
        snapshot="【统一接地快照（插件自动提供，每轮更新，不是用户说的话）】\n【角色自身】\n- 在线状态：已主动下线",
        players=None,
        allowed_tasks=[],
        trigger=TRIGGER_IDLE,
        now=NOW,
    )
    assert "不允许自主提交任务" in empty
    assert "在线玩家：未知" in empty
    assert "角色空闲达到阈值" in empty
    assert "已主动下线" in empty


# ------------------------------------------------------------------ budget + runner
def test_settle_turn_budget_actual_and_unknown(tmp_path):
    state, budget = make_budget(tmp_path, limit=1000, clock=FakeClock())
    reserve_turn_budget(budget, "c1", max_input_tokens=300, max_output_tokens=100)
    assert budget.remaining("autonomous", now=NOW) == 600
    assert settle_turn_budget(budget, "c1", input_tokens=120, output_tokens=30) is True
    assert budget.remaining("autonomous", now=NOW) == 850

    reserve_turn_budget(budget, "c2", max_input_tokens=200, max_output_tokens=50)
    assert budget.remaining("autonomous", now=NOW) == 600
    assert settle_turn_budget(budget, "c2", input_tokens=100, output_tokens=None) is False
    assert budget.remaining("autonomous", now=NOW) == 600
    state.close()


async def test_run_turn_settles_actual_usage_and_records_state(tmp_path):
    clock = FakeClock()
    state, budget = make_budget(tmp_path, limit=10000, clock=clock)
    runner = AutonomyRunner(AutonomyConfig(enabled=True, allowed_tasks=["woodcut.gather"]), budget, clock=clock)
    seen = []

    async def decide(context: str):
        seen.append(context)
        return ModelReply("TASK woodcut.gather {\"count\": 2}", input_tokens=300, output_tokens=100)

    outcome = await runner.run_turn(
        base_inputs(recent_task={"task_id": "t0", "status": "completed"}),
        decide,
        max_input_tokens=1000,
        max_output_tokens=200,
    )
    assert outcome.ran is True
    assert outcome.decision.action == ACTION_TASK
    assert outcome.decision.task == "woodcut.gather"
    assert outcome.decision.params == {"count": 2}
    assert outcome.reserved_tokens == 1200
    assert outcome.settled is True
    assert seen and "woodcut.gather" in seen[0]
    assert budget.remaining("autonomous", now=NOW) == 9600
    assert runner.state.last_turn_at == NOW
    assert runner.state.last_trigger == TRIGGER_IDLE
    assert runner.state.last_result == ACTION_TASK
    assert runner.state.last_task_result == {"task_id": "t0", "status": "completed"}
    assert runner.state.turns == 1
    state.close()


async def test_run_turn_without_usage_deducts_reservation(tmp_path):
    clock = FakeClock()
    state, budget = make_budget(tmp_path, limit=10000, clock=clock)
    runner = AutonomyRunner(AutonomyConfig(enabled=True), budget, clock=clock)

    async def decide(_context: str):
        return SILENT_TOKEN

    outcome = await runner.run_turn(
        base_inputs(allowed_tasks=[]),
        decide,
        max_input_tokens=800,
        max_output_tokens=200,
    )
    assert outcome.ran is True
    assert outcome.decision.action == ACTION_SILENT
    assert outcome.settled is False
    assert outcome.reserved_tokens == 1000
    assert budget.remaining("autonomous", now=NOW) == 9000
    assert runner.state.last_result == ACTION_SILENT
    state.close()


async def test_run_turn_skips_when_trigger_fails_or_budget_reserve_fails(tmp_path):
    clock = FakeClock()
    state, budget = make_budget(tmp_path, limit=100, clock=clock)
    calls = []

    async def decide(_context: str):
        calls.append(1)
        return SILENT_TOKEN

    disabled = AutonomyRunner(AutonomyConfig(enabled=False), budget, clock=clock)
    outcome = await disabled.run_turn(base_inputs(), decide)
    assert outcome.ran is False and outcome.reason == "disabled"
    assert disabled.state.turns == 0

    enabled = AutonomyRunner(AutonomyConfig(enabled=True), budget, clock=clock)
    # 剩余额度 > 0 通过触发检查，但预留上限超过剩余额度时不得调用模型
    outcome = await enabled.run_turn(base_inputs(), decide, max_input_tokens=200, max_output_tokens=50)
    assert outcome.ran is False and outcome.reason == "budget_exhausted"
    assert calls == []
    assert budget.remaining("autonomous", now=NOW) == 100
    assert enabled.state.last_turn_at is None
    state.close()


async def test_run_turn_model_error_and_task_finished_trigger(tmp_path):
    clock = FakeClock()
    state, budget = make_budget(tmp_path, limit=10000, clock=clock)
    runner = AutonomyRunner(AutonomyConfig(enabled=True), budget, clock=clock)

    async def boom(_context: str):
        raise RuntimeError("provider down")

    outcome = await runner.run_turn(
        base_inputs(),
        boom,
        max_input_tokens=500,
        max_output_tokens=100,
    )
    assert outcome.ran is True
    assert outcome.reason == "model_unavailable"
    assert outcome.decision is None
    assert outcome.settled is False
    assert budget.remaining("autonomous", now=NOW) == 9400
    assert runner.state.last_result == "model_unavailable"
    assert runner.state.last_turn_at == NOW

    # 间隔未到不触发；推进时间后可用“任务刚结束”来源再次触发
    skipped = await runner.run_turn(base_inputs(), boom)
    assert skipped.ran is False and skipped.reason == "idle_not_reached"

    clock.now += 10 * 60
    seen = []

    async def decide(context: str):
        seen.append(context)
        return ModelReply("GO 松林站", input_tokens=200, output_tokens=50)

    outcome = await runner.run_turn(
        base_inputs(trigger=TRIGGER_TASK_FINISHED, recent_task={"task_id": "t2", "status": "failed", "reason": "缺料"}),
        decide,
        max_input_tokens=600,
        max_output_tokens=100,
    )
    assert outcome.ran is True
    assert outcome.trigger == TRIGGER_TASK_FINISHED
    assert outcome.decision.action == ACTION_GO_PLACE and outcome.decision.place == "松林站"
    assert outcome.settled is True
    assert "任务刚刚结束" in seen[0] and "缺料" in seen[0]
    assert runner.state.last_trigger == TRIGGER_TASK_FINISHED
    assert runner.state.last_result == ACTION_GO_PLACE
    assert runner.state.last_task_result["task_id"] == "t2"
    assert budget.remaining("autonomous", now=clock.now) == 9400 - 250
    state.close()


async def test_run_turn_rejected_task_abandons_without_action(tmp_path):
    clock = FakeClock()
    state, budget = make_budget(tmp_path, limit=10000, clock=clock)
    runner = AutonomyRunner(AutonomyConfig(enabled=True, allowed_tasks=["woodcut.gather"]), budget, clock=clock)

    async def decide(_context: str):
        return "TASK farm.harvest {}"

    outcome = await runner.run_turn(base_inputs(), decide, max_input_tokens=100, max_output_tokens=50)
    assert outcome.ran is True
    assert outcome.decision.action == ACTION_ABANDON
    assert "白名单" in outcome.reason
    assert outcome.settled is False
    assert runner.state.last_result == ACTION_ABANDON
    assert budget.remaining("autonomous", now=NOW) == 9850
    state.close()
