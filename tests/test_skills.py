"""Tests for mcagent.skills (glue over player_client + TaskManager)."""

import asyncio
import pathlib
import tempfile
from types import SimpleNamespace

import pytest

from mcagent.player_client import PlayerClientError, PlayerClientTimeout, PlayerClientUnavailable
from mcagent.skills import CharacterSkills, SKILL_VERSIONS, clean_chat, format_status
from mcagent.state import StateStore
from mcagent.tasks import TaskManager


TASK_REGIONS = [
    {"name": "home_yard", "min": {"x": -4.0, "y": 63.0, "z": -4.0}, "max": {"x": 4.0, "y": 67.0, "z": 4.0}},
    {"name": "yard", "min": {"x": -2.0, "y": 63.0, "z": -2.0}, "max": {"x": 2.0, "y": 67.0, "z": 2.0}},
]
TASK_PLACES = [{"name": "station", "x": 3.0, "y": 64.0, "z": 4.0, "range": 2}]


def make_cfg(**pc):
    base = dict(
        max_move_distance=256.0,
        nav_timeout_seconds=65.0,
        timeout_seconds=5.0,
        follow_interval_seconds=2.0,
        follow_distance=3.0,
        follow_timeout_seconds=120.0,
        interact_targets=(),
        places=(),
        regions=(),
    )
    base.update(pc)
    return SimpleNamespace(player_client=SimpleNamespace(**base), limits=SimpleNamespace(chat_max_length=20))


def connected_status(x=0.0, y=111.0, z=0.0, **extra):
    data = {
        "state": "connected",
        "connected": True,
        "self": {"x": x, "y": y, "z": z, "health": 20, "food": 20, "gamemode": "survival", "on_ground": True},
        "players": ["Mono_official"],
        "motion": None,
    }
    data.update(extra)
    return data


class FakeClient:
    def __init__(self, status=None):
        self._status = status if status is not None else connected_status()
        self.calls = []
        self.move_result = {"result": "arrived", "elapsed_ms": 1200}
        self.move_exc = None
        self.chat_exc = None
        self.chat_result = {"accepted": True}
        self.inventory_result = {
            "items": [
                {"slot": 36, "name": "cobblestone", "count": 70},
                {"slot": 9, "name": "iron_pickaxe", "count": 1},
            ],
            "total_count": 71,
            "held_item": None,
            "held_slot": 0,
            "equipment": {"head": None, "torso": None, "legs": None, "feet": None, "offhand": None},
            "food": 14,
            "health": 20,
        }
        self.toss_result = {"tossed": {"name": "cobblestone", "count": 2}, "inventory": {"items": [{"name": "cobblestone", "count": 68}]}}
        self.eat_result = {"ate": {"name": "bread", "count": 1}, "food_before": 14, "food_after": 18}
        self.interact_result = {"interacted": {"name": "lever", "x": 0, "y": 111, "z": 5}}
        self.sort_result = {
            "sorted": {"merges": 1, "clicks": 3},
            "inventory": {
                "items": [
                    {"slot": 9, "name": "cobblestone", "count": 64},
                    {"slot": 36, "name": "cobblestone", "count": 6},
                ],
                "total_count": 70,
            },
        }
        self.turn_result = {"looked_at": {"x": 1, "y": 2, "z": 3}, "yaw_deg": 45}
        self.swim_result = {"result": "arrived", "distance": 0.8}
        self.shield_result = {"shield": "shield", "blocking": True, "hold_ms": 1200, "observed_ms": 1200}
        self.walk_door_result = {"result": "passed", "passed": True, "door_open": True}
        self.equip_exc = None
        self.quit_result = {"quit": True, "manual_exit": True}
        self.quit_exc = None
        self.login_result = {"login": True, "already_online": False, "state": "connecting"}
        self.login_exc = None
        self.status_delay = 0.0
        self.task_catalog_result = {
            "tasks": [
                {"name": "woodcut.gather", "title": "伐木", "params": {"region": "region_id", "count": "int>=1?"}},
            ]
        }
        self.task_run_result = {"ok": True, "accepted": True, "run_id": "r", "status": "running"}
        self.task_run_exc = None
        self.task_status_result = {"runs": [], "active": None, "suspended": []}
        self.task_status_exc = None
        self.task_cancel_result = {"ok": True, "cancelled": True, "status": "cancelled"}
        self.l2_actions_result = {
            "actions": [
                {"name": "go_to", "summary": "走到一个位置", "params": {"x": "number", "y": "number", "z": "number", "range": "number?"}},
                {"name": "dig_block", "summary": "挖掉指定坐标的一个方块", "params": {"x": "number", "y": "number", "z": "number"}},
                {"name": "place_block", "summary": "把背包里的方块放到指定坐标", "params": {"x": "number", "y": "number", "z": "number", "item": "string"}},
                {"name": "open", "summary": "打开箱子/熔炉/工作台", "params": {"x": "number", "y": "number", "z": "number"}},
                {"name": "craft", "summary": "合成物品", "params": {"item": "string", "count": "int?", "station": "{x,y,z}?"}},
                {"name": "observe", "summary": "观察自身状态、背包与附近实体", "params": {"radius": "number?"}},
            ]
        }
        self.l2_run_result = {
            "ok": True,
            "action": "dig_block",
            "status": "succeeded",
            "summary": "已挖掉方块 0,64,0",
            "reason": None,
            "at": 100,
            "data": {"block": {"x": 0, "y": 64, "z": 0, "after": "air"}},
        }
        self.l2_run_exc = None

    async def status(self):
        if self.status_delay:
            await asyncio.sleep(self.status_delay)
        current = self._status
        if isinstance(current, list):
            current = current.pop(0) if len(current) > 1 else current[0]
        if isinstance(current, Exception):
            raise current
        return current

    async def chat(self, message, request_id=None):
        self.calls.append(("chat", message, request_id))
        if self.chat_exc is not None:
            raise self.chat_exc
        return self.chat_result

    async def inventory(self):
        self.calls.append(("inventory",))
        if isinstance(self.inventory_result, Exception):
            raise self.inventory_result
        return self.inventory_result

    async def sort_inventory(self):
        self.calls.append(("sort_inventory",))
        if isinstance(self.sort_result, Exception):
            raise self.sort_result
        return self.sort_result

    async def turn(self, x, y, z):
        self.calls.append(("turn", x, y, z))
        if isinstance(self.turn_result, Exception):
            raise self.turn_result
        return self.turn_result

    async def walk_through_door(self, x, y, z, to_x, to_y, to_z, **kwargs):
        self.calls.append(("walk_through_door", x, y, z, to_x, to_y, to_z, kwargs))
        if isinstance(self.walk_door_result, Exception):
            raise self.walk_door_result
        return self.walk_door_result

    async def swim(self, x, y, z, **kwargs):
        self.calls.append(("swim", x, y, z, kwargs))
        if isinstance(self.swim_result, Exception):
            raise self.swim_result
        return self.swim_result

    async def shield(self, hold_ms=1200, offhand=False):
        self.calls.append(("shield", hold_ms, offhand))
        if isinstance(self.shield_result, Exception):
            raise self.shield_result
        return self.shield_result

    async def equip(self, item, destination="hand"):
        self.calls.append(("equip", item, destination))
        if self.equip_exc is not None:
            raise self.equip_exc
        return {"equipped": {"name": item, "destination": destination}}

    async def toss(self, item, count):
        self.calls.append(("toss", item, count))
        return self.toss_result

    async def eat(self, item=None):
        self.calls.append(("eat", item))
        if isinstance(self.eat_result, Exception):
            raise self.eat_result
        return self.eat_result

    async def interact(self, x, y, z):
        self.calls.append(("interact", x, y, z))
        return self.interact_result

    async def move(self, x, y, z, **kw):
        self.calls.append(("move", x, y, z, kw))
        if self.move_exc is not None:
            raise self.move_exc
        return self.move_result

    async def quit(self):
        self.calls.append(("quit",))
        if self.quit_exc is not None:
            raise self.quit_exc
        return self.quit_result

    async def login(self):
        self.calls.append(("login",))
        if self.login_exc is not None:
            raise self.login_exc
        return self.login_result

    async def task_catalog(self):
        self.calls.append(("task_catalog",))
        return self.task_catalog_result

    async def task_run(self, *, run_id, task, params=None, scope=None):
        self.calls.append(("task_run", run_id, task, params, scope))
        if self.task_run_exc is not None:
            raise self.task_run_exc
        result = dict(self.task_run_result)
        result["run_id"] = run_id
        return result

    async def task_status(self):
        self.calls.append(("task_status",))
        if self.task_status_exc is not None:
            raise self.task_status_exc
        return self.task_status_result

    async def task_cancel(self, run_id, reason="cancelled"):
        self.calls.append(("task_cancel", run_id, reason))
        return self.task_cancel_result

    async def l2_actions(self):
        self.calls.append(("l2_actions",))
        if isinstance(self.l2_actions_result, Exception):
            raise self.l2_actions_result
        return self.l2_actions_result

    async def l2_run(self, action, params=None, *, scope=None, timeout_ms=None, timeout=None):
        self.calls.append(("l2_run", action, params, scope, timeout_ms))
        if self.l2_run_exc is not None:
            raise self.l2_run_exc
        result = dict(self.l2_run_result)
        result.setdefault("action", action)
        return result


class FakeAudit:
    def __init__(self):
        self.records = []

    def write(self, record):
        self.records.append(record)


@pytest.fixture
def env(tmp_path):
    st = StateStore(tmp_path / "mono-a.sqlite3")
    stop_calls = []

    def stop_hook(task_id):
        stop_calls.append(task_id)

    mgr = TaskManager(st, clock=lambda: 1000.0, stop_hook=stop_hook)
    client = FakeClient()
    audit = FakeAudit()
    skills = CharacterSkills(
        client, mgr,
        config=make_cfg(regions=TASK_REGIONS, places=TASK_PLACES),
        audit=audit,
    )
    yield SimpleNamespace(skills=skills, client=client, mgr=mgr, st=st, stop_calls=stop_calls, audit=audit)
    st.close()


def run(coro):
    return asyncio.run(coro)


def test_clean_chat_strips_control_chars_and_clamps():
    assert clean_chat("\x00你好\r\n世界\x7f", 20) == "你好  世界"
    assert clean_chat("x" * 50, 20) == "x" * 20
    assert clean_chat(None) == "   ".strip()
    assert clean_chat("   ") == ""


def test_format_status_reports_connection_position_and_motion():
    text = format_status(connected_status(1.234, 111.0, -5.5))
    assert "在线" in text
    assert "(1.23, 111.00, -5.50)" in text
    assert "生命 20" in text and "饥饿 20" in text
    assert "没有进行中的移动" in text
    exited = format_status({"state": "quit", "manual_exit": True, "self": None})
    assert "手动退出" in exited
    offline = format_status({"state": "disconnected", "disconnect_reason": "kicked:x", "self": None})
    assert "已断线" in offline and "kicked:x" in offline


def test_say_sanitizes_truncates_and_audits(env):
    out = run(env.skills.say("hello\x00\nworld " + "z" * 40))
    assert "已在游戏内发言" in out
    sent = env.client.calls[0][1]
    assert len(sent) == 20
    assert "\x00" not in sent and "\n" not in sent
    assert env.audit.records[-1]["kind"] == "character.say"


def test_say_rejects_empty_and_reports_errors(env):
    assert "为空" in run(env.skills.say("  \x00 "))
    assert env.client.calls == []
    env.client.chat_exc = PlayerClientTimeout("t")
    assert "超时" in run(env.skills.say("hi"))
    env.client.chat_exc = PlayerClientError("not_connected")
    assert "发言失败" in run(env.skills.say("hi"))


def test_go_happy_path_records_intent_and_completes(env):
    out = run(env.skills.go(10, 111, 0, requester="qq:alex", task_id="char-go-1"))
    assert "已到达" in out
    task = env.mgr.get("char-go-1")
    assert task["status"] == "completed"
    assert task["skill_version"] == SKILL_VERSIONS["move"]
    assert task["intent_emitted"] == 1
    assert task["last_verified_step"] == "intent:move"
    assert task["completed_count"] == 1 and task["remaining_count"] == 0
    kind, x, y, z, kw = env.client.calls[0]
    assert kind == "move" and (x, y, z) == (10.0, 111.0, 0.0)
    assert kw["request_id"] == "char-go-1" and kw["timeout_ms"] == 65000


def test_go_rejects_too_far_without_creating_task(env):
    out = run(env.skills.go(1000, 111, 0, requester="qq:alex", task_id="t-far"))
    assert "超过上限" in out
    assert env.mgr.get("t-far") is None
    assert env.client.calls == []


def test_go_offline_rejects_without_creating_task(tmp_path):
    st = StateStore(tmp_path / "s.sqlite3")
    mgr = TaskManager(st)
    client = FakeClient(status={"state": "disconnected", "self": None})
    skills = CharacterSkills(client, mgr, config=make_cfg())
    out = run(skills.go(1, 2, 3, task_id="t-off"))
    assert "不在线" in out
    assert mgr.get("t-off") is None
    st.close()


def test_only_one_world_changing_task_and_idempotent_task_id(env):
    assert run(env.skills.go(5, 111, 0, task_id="t1")).startswith("已到达")
    # same id, same goal: not re-executed
    again = run(env.skills.go(5, 111, 0, task_id="t1"))
    assert "不重复执行" in again
    assert len([c for c in env.client.calls if c[0] == "move"]) == 1
    # same id, different goal
    diff = run(env.skills.go(6, 111, 0, task_id="t1"))
    assert "同号不同目标" in diff


def test_go_backend_rejection_fails_task_without_unknown(env):
    env.client.move_exc = PlayerClientError("busy")
    out = run(env.skills.go(5, 111, 0, task_id="t-busy"))
    assert "移动失败" in out
    assert env.mgr.get("t-busy")["status"] == "failed"


def test_go_timeout_marks_unknown_then_verifies_without_resend(env):
    env.client.move_exc = PlayerClientTimeout("slow")
    env.client._status = connected_status(x=2.0, z=0.0)
    out = run(env.skills.go(5, 111, 0, task_id="t-to", range_radius=2))
    assert "结果不确定" in out and "已经到目标附近" in out
    task = env.mgr.get("t-to")
    assert task["status"] == "completed"
    moves = [c for c in env.client.calls if c[0] == "move"]
    assert len(moves) == 1, "after timeout the move must never be re-sent"


def test_go_timeout_far_away_pauses_and_never_resends(env):
    env.client.move_exc = PlayerClientTimeout("slow")
    env.client._status = connected_status(x=50.0, z=0.0)
    out = run(env.skills.go(5, 111, 0, task_id="t-to2"))
    assert "结果不确定" in out and "等确认" in out
    assert env.mgr.get("t-to2")["status"] == "paused"
    assert len([c for c in env.client.calls if c[0] == "move"]) == 1


def test_go_unavailable_after_intent_marks_unknown(env):
    env.client.move_exc = PlayerClientUnavailable("down")
    out = run(env.skills.go(5, 111, 0, task_id="t-down"))
    assert "结果不确定" in out
    assert env.mgr.get("t-down")["status"] == "unknown_result"


def test_go_timeout_when_status_unreadable_keeps_unknown(env):
    env.client.move_exc = PlayerClientTimeout("slow")
    env.client._status = [connected_status(), PlayerClientUnavailable("down")]
    out = run(env.skills.go(5, 111, 0, task_id="t-unk"))
    assert "结果不确定" in out and "没有重发" in out
    assert env.mgr.get("t-unk")["status"] == "unknown_result"


def test_go_stopped_by_backend_marks_task_stopped(env):
    env.client.move_result = {"result": "stopped"}
    out = run(env.skills.go(5, 111, 0, task_id="t-stop"))
    assert "叫停" in out
    assert env.mgr.get("t-stop")["status"] == "stopped"


def test_stop_triggers_hook_once_and_reports(env):
    env.client.move_result = {"result": "stopped"}
    run(env.skills.go(5, 111, 0, task_id="t1"))
    env.stop_calls.clear()
    # task already stopped -> no duplicate signal
    assert "不用再叫停" in env.skills.stop("t1")
    assert env.stop_calls == []
    assert "没有正在做的事" in env.skills.stop()


def test_stop_active_task_calls_stop_hook(env):
    env.mgr.submit(task_id="t-run", source="user", requester="qq:a", goal="move_to(1,2,3,range=1)")
    env.mgr.start("t-run", skill_version=SKILL_VERSIONS["move"])
    out = env.skills.stop()
    assert "已叫停" in out
    assert env.stop_calls == ["t-run"]
    assert env.mgr.get("t-run")["status"] == "stopped"
    assert "不用再叫停" in env.skills.stop("t-run")


def test_stop_hook_failure_still_keeps_task_stopped(tmp_path):
    st = StateStore(tmp_path / "s.sqlite3")

    def boom(task_id):
        raise RuntimeError("sidecar down")

    mgr = TaskManager(st, stop_hook=boom)
    mgr.submit(task_id="t1", source="user", requester="qq:a", goal="g")
    mgr.start("t1", skill_version=SKILL_VERSIONS["move"])
    skills = CharacterSkills(FakeClient(), mgr, config=make_cfg())
    out = skills.stop("t1")
    assert "已叫停" in out or "已标记" in out
    assert mgr.get("t1")["status"] == "stopped"
    st.close()


def test_task_fail_transitions():
    # direct test that unknown_result cannot be failed

    with tempfile.TemporaryDirectory() as d:
        store = StateStore(pathlib.Path(d) / "x.sqlite3")
        mgr = TaskManager(store)
        mgr.submit(task_id="a", source="user", requester="r", goal="g")
        assert mgr.fail("a", "rejected").ok
        assert mgr.get("a")["status"] == "failed"
        mgr.submit(task_id="b", source="user", requester="r", goal="g")
        mgr.start("b", skill_version="s")
        mgr.mark_step("b", "intent", intent_emitted=True)
        assert mgr.mark_unknown("b", "lost").ok
        assert not mgr.fail("b", "x").ok
        store.close()


def test_go_no_path_fails_with_unreachable_explanation(env):
    env.client.move_result = {"result": "no_path", "elapsed_ms": 300}
    out = run(env.skills.go(20.5, 111, 5.5, task_id="t-np"))
    assert "无法到达" in out and "没有可行路径" in out
    assert env.mgr.get("t-np")["status"] == "failed"


def test_go_stuck_pauses_and_explains(env):
    env.client.move_result = {"result": "stuck", "replans": 2, "elapsed_ms": 15000}
    out = run(env.skills.go(20.5, 125, 5.5, task_id="t-stuck"))
    assert "卡住" in out and "已暂停" in out and "2 次" in out
    task = env.mgr.get("t-stuck")
    assert task["status"] == "paused"
    assert "卡住" in task["reason"]


def test_paused_task_does_not_block_new_submission(env):
    env.client.move_result = {"result": "stuck", "replans": 2, "elapsed_ms": 15000}
    out = run(env.skills.go(20.5, 125, 5.5, task_id="t-stuck"))
    assert "已暂停" in out and env.mgr.get("t-stuck")["status"] == "paused"
    # paused 不占根任务槽：可以提交新任务；旧的 paused 任务仍在表里，可查可停
    out = run(env.skills.submit_task("woodcut.gather", {"region": "yard"}, task_id="t-new"))
    assert "开始做砍树" in out
    assert env.mgr.get("t-new")["status"] == "running"
    assert env.mgr.get("t-stuck")["status"] == "paused"
    assert "已暂停" in run(env.skills.task_status("t-stuck"))
    assert env.skills.stop("t-stuck") == "已叫停。"
    assert env.mgr.get("t-stuck")["status"] == "stopped"


def test_go_death_fails_task_and_mentions_respawn_check(env):
    env.client.move_result = {"result": "died", "elapsed_ms": 5000}
    out = run(env.skills.go(20.5, 111, 5.5, task_id="t-died"))
    assert "角色死亡" in out and "复活" in out
    assert env.mgr.get("t-died")["status"] == "failed"


def test_go_rejected_while_dead(tmp_path):
    st = StateStore(tmp_path / "s.sqlite3")
    mgr = TaskManager(st)
    client = FakeClient(status=connected_status(dead=True, death_count=1))
    skills = CharacterSkills(client, mgr, config=make_cfg())
    out = run(skills.go(5, 111, 0, task_id="t-dead"))
    assert "已死亡" in out
    assert mgr.get("t-dead") is None
    assert client.calls == []
    st.close()


def test_format_status_reports_death_and_respawn():
    text = format_status(connected_status(
        dead=False,
        death_count=2,
        last_death={"x": 3, "y": 70, "z": 4},
        last_respawn={"x": -48.5, "y": 86, "z": -8.5},
    ))
    assert "累计死亡 2 次" in text and "(3, 70, 4)" in text
    assert "最近复活位置" in text and "(-48.5, 86, -8.5)" in text
    dead_text = format_status(connected_status(dead=True, death_count=1, last_death={"x": 1, "y": 2, "z": 3}))
    assert "已死亡" in dead_text


def test_inventory_formats_items_equipment_and_food(env):
    out = run(env.skills.inventory())
    assert "背包共 71 件物品" in out
    assert "cobblestone ×70" in out and "iron_pickaxe ×1" in out
    assert "主手：无" in out and "装备：头 无" in out
    assert "生命 20，饥饿 14" in out


def test_inventory_error_is_reported(env):
    env.client.inventory_result = PlayerClientError("not_connected")
    assert "背包读取失败" in run(env.skills.inventory())


def test_sort_inventory_merges_and_reports_or_noop(env):
    out = run(env.skills.sort_inventory())
    assert env.client.calls[-1] == ("sort_inventory",)
    assert "合并 1 次" in out and "共 70 件" in out
    assert "cobblestone ×64" in out and "cobblestone ×6" in out
    env.client.sort_result = {"sorted": {"merges": 0, "clicks": 0}, "inventory": {"items": [], "total_count": 0}}
    out2 = run(env.skills.sort_inventory())
    assert "没有可合并" in out2
    env.client.sort_result = PlayerClientError("not_connected")
    assert "背包整理失败" in run(env.skills.sort_inventory())
    env.client.sort_result = PlayerClientTimeout("timeout")
    assert "超时" in run(env.skills.sort_inventory())


def test_equip_hand_and_head_and_rejects_bad_destination(env):
    assert "已把 iron_pickaxe 装备到主手" in run(env.skills.equip("iron_pickaxe", "hand"))
    assert "已把 iron_helmet 装备到head" in run(env.skills.equip("iron_helmet", "head"))
    assert env.client.calls[-1] == ("equip", "iron_helmet", "head")
    assert "未知装备位置" in run(env.skills.equip("x", "tail"))
    assert "未指定物品" in run(env.skills.equip(""))
    env.client.equip_exc = PlayerClientError("item_not_found")
    assert "装备失败" in run(env.skills.equip("diamond", "hand"))


def test_toss_reports_remaining_and_validates_count(env):
    out = run(env.skills.toss("cobblestone", 2))
    assert "已丢弃 cobblestone ×2" in out and "背包剩余 68" in out
    assert env.client.calls[-1] == ("toss", "cobblestone", 2)
    assert "正整数" in run(env.skills.toss("cobblestone", 0))
    assert "正整数" in run(env.skills.toss("cobblestone", "x"))
    assert run(env.skills.toss("cobblestone", 0)) != ""
    assert len([c for c in env.client.calls if c[0] == "toss"]) == 1


def test_eat_reports_food_change_and_errors(env):
    out = run(env.skills.eat())
    assert "已吃下 bread" in out and "饥饿 14 → 18" in out
    env.client.eat_result = PlayerClientError("no_food")
    assert "进食失败" in run(env.skills.eat())


def test_interact_denied_when_not_whitelisted(tmp_path):
    st = StateStore(tmp_path / "s.sqlite3")
    mgr = TaskManager(st)
    client = FakeClient()
    audit = FakeAudit()
    skills = CharacterSkills(client, mgr, config=make_cfg(interact_targets=()), audit=audit)
    out = run(skills.interact(0, 111, 5))
    assert "不在授权交互白名单" in out
    assert client.calls == []
    assert audit.records[-1]["kind"] == "character.interact.denied"
    st.close()


def test_interact_allowed_only_for_whitelisted_coords(tmp_path):
    st = StateStore(tmp_path / "s.sqlite3")
    mgr = TaskManager(st)
    client = FakeClient()
    audit = FakeAudit()
    skills = CharacterSkills(client, mgr, config=make_cfg(interact_targets=("0,111,5",)), audit=audit)
    out = run(skills.interact(0.4, 111, 5))
    assert "已操作 lever" in out and "位置 0,111,5" in out
    assert client.calls[-1] == ("interact", 0, 111, 5)
    assert audit.records[-1]["kind"] == "character.interact"
    # neighbouring unauthorized lever is rejected, nothing sent
    denied = run(skills.interact(1, 111, 5))
    assert "不在授权交互白名单" in denied
    assert len(client.calls) == 1
    st.close()


def test_turn_reports_yaw_and_validates(env):
    env.client.turn_result = {"looked_at": {"x": 5, "y": 111, "z": 5}, "yaw_deg": -90}
    out = run(env.skills.turn(5, 111, 5))
    assert "已转向" in out and "-90" in out
    assert env.client.calls[-1] == ("turn", 5.0, 111.0, 5.0)
    assert "坐标无效" in run(env.skills.turn("x", 1, 1))
    env.client.turn_result = PlayerClientError("not_connected")
    assert "转向失败" in run(env.skills.turn(1, 1, 1))


def test_go_sneak_flag_is_passed_to_backend(env):
    out = run(env.skills.go(1, 111, 1, sneak=True))
    assert "已到达" in out
    move_call = [c for c in env.client.calls if c[0] == "move"][-1]
    assert move_call[4]["sneak"] is True


def test_swim_reports_arrival_timeout_and_errors(env):
    out = run(env.skills.swim(6, 111, 12))
    assert "已游到" in out and "0.8" in out
    call = env.client.calls[-1]
    assert call[0] == "swim" and call[1:4] == (6.0, 111.0, 12.0)
    env.client.swim_result = {"result": "timeout", "distance": 3.0}
    assert "超时" in run(env.skills.swim(6, 111, 12))
    env.client.swim_result = PlayerClientTimeout("slow")
    assert "结果未知" in run(env.skills.swim(6, 111, 12))
    env.client.swim_result = PlayerClientError("not_connected")
    assert "游泳失败" in run(env.skills.swim(6, 111, 12))
    env.client.swim_result = {"result": "arrived", "distance": 0.8}
    assert "坐标无效" in run(env.skills.swim("x", 1, 1))


def test_shield_holds_at_least_one_second_and_reports(env):
    out = run(env.skills.shield(1200))
    assert "已举盾格挡" in out
    assert env.client.calls[-1] == ("shield", 1200, False)
    # 低于 1 秒的请求被抬到 1 秒
    run(env.skills.shield(100))
    assert env.client.calls[-1] == ("shield", 1000, False)
    env.client.shield_result = {"shield": "shield", "blocking": True, "observed_ms": 400}
    assert "未达到 1 秒" in run(env.skills.shield(1200))
    env.client.shield_result = PlayerClientError("no_shield")
    assert "举盾失败" in run(env.skills.shield(1200))
    assert "整数" in run(env.skills.shield("abc"))


def _clocked_env(tmp_path, places, statuses, move_result=None):
    st = StateStore(tmp_path / "commission.sqlite3")
    clock = {"t": 0.0}

    def mono():
        return clock["t"]

    async def sleep(seconds):
        clock["t"] += seconds
        await asyncio.sleep(0)

    mgr = TaskManager(st, clock=lambda: 1000.0, stop_hook=lambda tid: None)
    client = FakeClient(status=list(statuses))
    if move_result is not None:
        client.move_result = move_result
    audit = FakeAudit()
    cfg = make_cfg(places=places)
    skills = CharacterSkills(client, mgr, config=cfg, audit=audit, sleep=sleep, monotonic=mono)
    return SimpleNamespace(skills=skills, client=client, mgr=mgr, st=st, audit=audit, clock=clock)


STATION = {
    "name": "松林站", "x": 32.0, "y": 111.0, "z": 0.0,
    "range": 2, "stay_seconds": 10.0, "open_doors": [[30, 111, 0]],
}


def test_commission_to_place_moves_opens_door_stays_chats_once_and_is_idempotent(tmp_path):
    statuses = [connected_status(0, 111, 0)] + [connected_status(32, 111, 0)] * 40
    env = _clocked_env(
        tmp_path, [STATION], statuses,
        move_result={"result": "arrived", "elapsed_ms": 1200, "doors_opened": ["30,111,0"]},
    )
    res = run(env.skills.commission_to_place("松林站", requester="alice", task_id="t-g12"))
    assert res["ok"] is True and res["arrived"] is True and res["notify_qq"] is True
    assert res["stayed_seconds"] >= 10.0
    assert "松林站" in res["qq_text"]
    moves = [c for c in env.client.calls if c[0] == "move"]
    assert len(moves) == 2, "先到门前、再过门后到终点"
    assert abs(moves[0][1] - 28.6) < 0.05 and moves[0][2] == 111.0 and abs(moves[0][3] - 0.5) < 0.05
    assert moves[-1][1:4] == (32.0, 111.0, 0.0)
    assert moves[-1][4]["range_radius"] == 2
    door_calls = [c for c in env.client.calls if c[0] == "walk_through_door"]
    assert len(door_calls) == 1
    assert door_calls[0][1:4] == (30, 111, 0)
    assert abs(door_calls[0][4] - 32.4) < 0.05 and door_calls[0][5] == 111.0 and abs(door_calls[0][6] - 0.5) < 0.05
    chats = [c for c in env.client.calls if c[0] == "chat"]
    assert len(chats) == 1 and "松林站" in chats[0][1]

    # 同号重复提交：不重复移动、不重复发言、不再报 QQ
    again = run(env.skills.commission_to_place("松林站", requester="alice", task_id="t-g12"))
    assert again["duplicate"] is True and again["notify_qq"] is False
    assert len([c for c in env.client.calls if c[0] == "move"]) == 2
    assert len([c for c in env.client.calls if c[0] == "walk_through_door"]) == 1
    assert len([c for c in env.client.calls if c[0] == "chat"]) == 1
    env.st.close()


def test_commission_unregistered_place_and_failed_move_never_report(tmp_path):
    statuses = [connected_status(0, 111, 0)] * 5
    env = _clocked_env(tmp_path, [STATION], statuses)
    miss = run(env.skills.commission_to_place("不存在站"))
    assert miss["ok"] is False and miss["notify_qq"] is False
    assert "未登记" in miss["message"] and "松林站" in miss["message"]

    env2 = _clocked_env(tmp_path / "x", [STATION], [connected_status(0, 111, 0)] * 5,
                        move_result={"result": "no_path", "elapsed_ms": 300})
    bad = run(env2.skills.commission_to_place("松林站", task_id="t-bad"))
    assert bad["ok"] is False and bad["arrived"] is False and bad["notify_qq"] is False
    assert len([c for c in env2.client.calls if c[0] == "chat"]) == 0
    assert "未汇报到达" in bad["message"]


def test_commission_leaving_before_stay_ends_is_not_reported(tmp_path):
    statuses = [connected_status(0, 111, 0), connected_status(32, 111, 0), connected_status(0, 111, 0)]
    env = _clocked_env(tmp_path, [STATION], statuses)
    res = run(env.skills.commission_to_place("松林站", task_id="t-left"))
    assert res["arrived"] is False and res["notify_qq"] is False
    assert len([c for c in env.client.calls if c[0] == "chat"]) == 0
    assert "未停留" in res["message"]


# ---------------------------------------------------------------- 主动下线 + 叫醒（go_offline / come_online）
def manual_exit_status(**extra):
    data = {
        "state": "quit",
        "connected": False,
        "manual_exit": True,
        "self": None,
        "players": [],
        "motion": None,
        "last_exit_at": 1766200000000,
        "last_exit_reason": "manual_exit",
    }
    data.update(extra)
    return data


def test_format_status_reports_last_exit_time_when_offline_only():
    text = format_status(manual_exit_status())
    assert "手动退出" in text
    expected = __import__("time").strftime("%Y-%m-%d %H:%M:%S", __import__("time").localtime(1766200000.0))
    assert f"最近退出时间：{expected}" in text
    assert "manual_exit" in text
    online = format_status(connected_status(last_exit_at=1766200000000, last_exit_reason="manual_exit"))
    assert "最近退出时间" not in online


def test_go_offline_quits_then_confirms_manual_exit_and_audits(env):
    env.client._status = [connected_status(), manual_exit_status()]
    out = run(env.skills.go_offline("歇一会儿", requester="u1"))
    assert "已主动下线" in out
    assert ("quit",) in env.client.calls
    assert "歇一会儿" not in out, "原因只进审计，不回显给对话"
    rec = env.audit.records[-1]
    assert rec["kind"] == "character.offline" and rec["ok"] is True
    assert rec["reason"] == "歇一会儿" and rec["requester"] == "u1"
    assert rec["last_exit_at"] == 1766200000000 and rec["last_exit_reason"] == "manual_exit"


def test_go_offline_is_idempotent_when_already_offline(env):
    env.client._status = manual_exit_status()
    out = run(env.skills.go_offline(requester="u1"))
    assert "已经处于主动下线" in out
    assert not any(c[0] == "quit" for c in env.client.calls)


def test_go_offline_refuses_when_not_connected_or_backend_unsupported(env):
    env.client._status = {"state": "disconnected", "self": None, "disconnect_reason": "end:x"}
    out = run(env.skills.go_offline())
    assert "不是在线状态" in out and "自动重连" in out
    assert not any(c[0] == "quit" for c in env.client.calls)

    env.client._status = connected_status()
    env.client.quit = None
    assert "不支持主动下线" in run(env.skills.go_offline())


def test_go_offline_refuses_while_active_task_or_moving(env):
    submitted = env.mgr.submit(
        task_id="t-active", source="user", requester="u", goal="move_to(1,64,1)", action_scope="move"
    )
    assert submitted.ok
    env.client._status = connected_status()
    out = run(env.skills.go_offline(requester="u1"))
    assert "拒绝下线" in out and "等待中" in out and "t-active" not in out
    assert not any(c[0] == "quit" for c in env.client.calls)
    assert env.audit.records[-1]["kind"] == "character.offline.denied"
    assert env.audit.records[-1]["reason"] == "active_task"

    # 叫停后无未完成任务，再因“正在移动”拒绝
    assert env.mgr.stop("t-active").ok
    env.client._status = connected_status(motion={"type": "move", "request_id": "m1", "target": {"x": 1, "y": 64, "z": 1}})
    out = run(env.skills.go_offline(requester="u1"))
    assert "移动或跟随中" in out
    assert not any(c[0] == "quit" for c in env.client.calls)
    assert env.audit.records[-1]["kind"] == "character.offline.denied"
    assert env.audit.records[-1]["reason"] == "moving"


def test_go_offline_reports_timeout_error_and_unconfirmed_status(env):
    env.client._status = connected_status()
    env.client.quit_exc = PlayerClientTimeout("t")
    out = run(env.skills.go_offline())
    assert "超时" in out and "未知" in out
    assert env.audit.records[-1]["kind"] == "character.offline.unknown"

    env.client.quit_exc = PlayerClientError("not_connected")
    assert "下线失败" in run(env.skills.go_offline())
    assert env.audit.records[-1]["kind"] == "character.offline.failed"

    # 请求返回但回查仍是 connected：不谎称已下线
    env.client.quit_exc = None
    env.client._status = connected_status()
    out = run(env.skills.go_offline())
    assert "未能确认已退出" in out and "在线" in out
    assert env.audit.records[-1]["kind"] == "character.offline.unknown"

    # 状态读取失败也不谎称已下线
    env.client._status = PlayerClientUnavailable("down")
    assert "状态不可用" in run(env.skills.go_offline())


def test_come_online_wakes_manual_exit_and_waits_until_connected(tmp_path):
    statuses = [
        manual_exit_status(),
        {"state": "connecting", "connected": False, "manual_exit": False, "self": None},
        connected_status(),
    ]
    env = _clocked_env(tmp_path, [], statuses)
    res = run(env.skills.come_online(requester="u1"))
    assert res["ok"] is True and res["already_online"] is False and res["state"] == "connected"
    assert [c for c in env.client.calls if c[0] == "login"] == [("login",)]
    kinds = [r["kind"] for r in env.audit.records]
    assert "character.wake.started" in kinds and "character.wake" in kinds
    assert env.audit.records[-1]["ok"] is True
    assert env.clock["t"] >= 0.5, "连接中时轮询等待，不立刻判成功"


def test_come_online_is_idempotent_online_and_skips_unexpected_disconnect(env):
    env.client._status = connected_status()
    res = run(env.skills.come_online())
    assert res["ok"] is True and res["already_online"] is True
    assert env.client.calls == []

    env.client._status = {"state": "connecting", "connected": False, "self": None}
    res = run(env.skills.come_online())
    assert res["ok"] is True and res["already_online"] is True and res["state"] == "connecting"
    assert env.client.calls == []

    env.client._status = {"state": "disconnected", "self": None, "disconnect_reason": "end:x"}
    res = run(env.skills.come_online())
    assert res["ok"] is False and "不是主动下线状态" in res["message"]
    assert not any(c[0] == "login" for c in env.client.calls)

    env.client._status = manual_exit_status()
    env.client.login = None
    res = run(env.skills.come_online())
    assert res["ok"] is False and "不支持叫醒上线" in res["message"]


def test_come_online_reports_timeout_failure_and_unavailable(tmp_path):
    env = _clocked_env(
        tmp_path, [], [manual_exit_status(), {"state": "connecting", "connected": False, "self": None}]
    )
    res = run(env.skills.come_online(requester="u1"))
    assert res["ok"] is False and res["state"] == "connecting"
    assert "15 秒内未确认连接" in res["message"]
    assert env.audit.records[-1]["kind"] == "character.wake"
    assert env.audit.records[-1]["ok"] is False and env.audit.records[-1]["reason"] == "connect_timeout"

    env2 = _clocked_env(tmp_path / "e", [], [manual_exit_status()])
    env2.client.login_exc = PlayerClientError("not_manual_exit")
    res = run(env2.skills.come_online())
    assert res["ok"] is False and "叫醒上线失败" in res["message"]

    env3 = _clocked_env(tmp_path / "u", [], [PlayerClientUnavailable("down")])
    res = run(env3.skills.come_online())
    assert res["ok"] is False and "状态不可用" in res["message"]
    assert not any(c[0] == "login" for c in env3.client.calls)


def test_probe_status_returns_none_on_slow_backend(env):
    env.client._status = connected_status()
    env.client.status_delay = 0.2
    assert run(env.skills.probe_status(timeout=0.05)) is None
    assert run(env.skills.probe_status(timeout=1.0)) is not None


def test_task_catalog_formats_and_reports_unsupported(env):
    text = run(env.skills.task_catalog())
    assert "woodcut.gather" in text and "伐木" in text and "region:region_id" in text
    assert "逐块坐标" in text
    env.client.task_catalog_result = {"tasks": []}
    assert "暂无已注册任务" in run(env.skills.task_catalog())
    env.client.task_catalog = None
    assert "不支持任务目录" in run(env.skills.task_catalog())


def test_task_catalog_lists_registered_regions_for_natural_language(env):
    text = run(env.skills.task_catalog())
    assert "已登记授权区域" in text
    assert "home_yard（x -4..4，y 63..67，z -4..4）" in text
    assert "yard（x -2..2，y 63..67，z -2..2）" in text
    assert "不要让用户点任务名或区域 ID" in text
    assert "min:[x,y,z]" in text


def test_task_catalog_in_blacklist_mode_marks_regions_as_forbidden(env):
    env.skills.config = make_cfg(regions=TASK_REGIONS, places=TASK_PLACES, regions_whitelist=False)
    text = run(env.skills.task_catalog())
    assert "已登记禁区" in text and "黑名单模式" in text
    assert "已登记授权区域" not in text


def test_submit_task_creates_root_binds_run_and_audits(env):
    out = run(env.skills.submit_task("woodcut.gather", {"region": "home_yard", "count": 2}, task_id="t1", requester="u1"))
    assert "开始做砍树" in out and "t1" not in out
    row = env.mgr.get("t1")
    assert row["status"] == "running"
    assert row["run_id"] == "t1" and row["task_name"] == "woodcut.gather"
    assert row["task_params"] == '{"count":2,"region":"home_yard"}'
    assert row["intent_emitted"] == 1
    assert ("task_run", "t1", "woodcut.gather", {"region": "home_yard", "count": 2}, {
        "regions": [{"id": "home_yard", "min": {"x": -4.0, "y": 63.0, "z": -4.0}, "max": {"x": 4.0, "y": 67.0, "z": 4.0}}],
    }) in env.client.calls
    assert env.audit.records[-1]["kind"] == "character.task.accepted"
    # 同号同目标且已运行：不重复提交
    again = run(env.skills.submit_task("woodcut.gather", {"region": "home_yard", "count": 2}, task_id="t1"))
    assert "已经在做了" in again
    assert sum(1 for c in env.client.calls if c[0] == "task_run") == 1


def test_submit_task_rejects_bad_input_offline_dead_and_second_task(env):
    assert "任务名我不认识" in run(env.skills.submit_task("Bad Name", {}))
    assert "参数格式不对" in run(env.skills.submit_task("woodcut.gather", ["x"]))
    assert env.client.calls == []

    env.client._status = {"state": "disconnected", "self": None}
    assert "我现在不在线" in run(env.skills.submit_task("woodcut.gather", {}))
    env.client._status = connected_status(dead=True)
    assert "我现在死了" in run(env.skills.submit_task("woodcut.gather", {}))

    env.client._status = connected_status()
    assert "开始做" in run(env.skills.submit_task("woodcut.gather", {}, task_id="t1"))
    second = run(env.skills.submit_task("terrain.flatten", {"region": "yard"}, task_id="t2"))
    assert "正在执行其他任务" in second
    assert env.mgr.get("t2") is None
    assert "已经用在别的事情上" in run(env.skills.submit_task("mine.collect", {}, task_id="t1"))


def test_submit_task_backend_reject_and_ambiguous_result(env):
    env.client.task_run_exc = PlayerClientError("raw_coordinates_rejected")
    out = run(env.skills.submit_task("woodcut.gather", {"cells": [[1, 2, 3]]}, task_id="t1"))
    assert "没做成" in out and "被拒绝" in out and "raw_coordinates_rejected" not in out
    assert env.mgr.get("t1")["status"] == "failed" and env.mgr.get("t1")["reason"] == "backend_rejected"

    env.client.task_run_exc = PlayerClientTimeout("slow")
    out = run(env.skills.submit_task("woodcut.gather", {}, task_id="t2"))
    assert "受理结果未知" in out
    row = env.mgr.get("t2")
    assert row["status"] == "unknown_result" and row["run_status"] == "unknown"
    # 不自动重发
    assert sum(1 for c in env.client.calls if c[0] == "task_run") == 2
    assert env.skills.stop("t2") == "已叫停。"

    env.client.task_run_exc = PlayerClientUnavailable("down")
    out = run(env.skills.submit_task("woodcut.gather", {}, task_id="t3"))
    assert "联系不上身体" in out and "down" not in out
    assert env.mgr.get("t3")["status"] == "unknown_result"


def test_task_status_syncs_backend_result_and_handles_restart(env):
    run(env.skills.submit_task("woodcut.gather", {"region": "yard"}, task_id="t1"))
    env.client.task_status_result = {
        "runs": [{"run_id": "t1", "state": "finished", "result_status": "succeeded"}],
        "active": None,
        "suspended": [],
    }
    out = run(env.skills.task_status("t1"))
    assert "正在做的事：砍树（已完成）" in out
    assert "completed" not in out and "succeeded" not in out and "t1" not in out
    assert env.mgr.get("t1")["status"] == "completed"

    run(env.skills.submit_task("terrain.flatten", {}, task_id="t2"))
    env.client.task_status_result = {
        "runs": [{"run_id": "t2", "state": "finished", "result_status": "blocked", "cancelled": None}],
        "active": None,
        "suspended": [],
    }
    out = run(env.skills.task_status())
    assert "正在做的事：整平（已暂停）" in out
    assert "blocked" not in out and "paused" not in out and "t2" not in out
    assert env.skills.stop("t2") == "已叫停。"

    run(env.skills.submit_task("mine.collect", {}, task_id="t3"))
    env.client.task_status_result = {"runs": [], "active": None, "suspended": []}
    out = run(env.skills.task_status("t3"))
    assert "没查到这件事的最新进度" in out and "不会自动重做" in out
    assert env.mgr.get("t3")["status"] == "running"

    assert "没找到这件事的记录" in run(env.skills.task_status("ghost"))


def test_submit_task_resolves_only_requested_scope_and_rejects_unregistered(env):
    # 无 region/place 的语义参数不带 scope
    out = run(env.skills.submit_task("terrain.flatten", {"target_y": 64}, task_id="tf1"))
    assert "开始做整平" in out
    call = [c for c in env.client.calls if c[0] == "task_run"][-1]
    assert call[3] == {"target_y": 64} and call[4] is None
    assert env.skills.stop("tf1") == "已叫停。"

    out = run(env.skills.submit_task("move.to", {"place": "station"}, task_id="mv1", requester="u1"))
    assert "开始做走过去" in out
    call = [c for c in env.client.calls if c[0] == "task_run"][-1]
    assert call[4] == {"places": [{"id": "station", "x": 3.0, "y": 64.0, "z": 4.0, "range": 2}]}
    assert env.skills.stop("mv1") == "已叫停。"

    out = run(env.skills.submit_task("woodcut.gather", {"region": "home_yard", "count": 1}, task_id="wc1"))
    assert "开始做砍树" in out
    call = [c for c in env.client.calls if c[0] == "task_run"][-1]
    assert call[4] == {
        "regions": [{"id": "home_yard", "min": {"x": -4.0, "y": 63.0, "z": -4.0}, "max": {"x": 4.0, "y": 67.0, "z": 4.0}}],
    }
    assert env.skills.stop("wc1") == "已叫停。"

    before = len(env.client.calls)
    out = run(env.skills.submit_task("move.to", {"place": "ghost"}, task_id="mv2"))
    assert "未登记地点 ghost" in out and "station" in out
    assert env.mgr.get("mv2") is None
    out = run(env.skills.submit_task("woodcut.gather", {"region": "ghost"}, task_id="wc2"))
    assert "未登记区域 ghost" in out and "home_yard" in out
    assert env.mgr.get("wc2") is None
    out = run(env.skills.submit_task("move.to", {"place": 123}, task_id="mv3"))
    assert "place 必须是登记地点 ID" in out
    assert len(env.client.calls) == before


def test_l2_catalog_and_actions_catalog_combine_actions_and_tasks(env):
    text = run(env.skills.l2_actions_text())
    assert "基本动作" in text and "go_to" in text and "x:number" in text
    assert env.client.calls[-1] == ("l2_actions",)

    actions_text = run(env.skills.actions_catalog("actions"))
    assert actions_text.startswith(text)
    assert "角色动作" in actions_text and "say" in actions_text
    tasks_only = run(env.skills.actions_catalog("tasks"))
    assert "已注册任务" in tasks_only and "woodcut.gather" in tasks_only
    both = run(env.skills.actions_catalog("all"))
    assert "go_to" in both and "woodcut.gather" in both

    env.client.l2_actions = None
    assert "不支持基本动作目录" in run(env.skills.l2_actions_text())
    assert "不支持基本动作目录" in run(env.skills.actions_catalog("all"))
    assert "没有能动的身体后端" in run(env.skills.run_do("dig_block", {"x": 0, "y": 64, "z": 0}))


def test_run_do_l2_dig_block_resolves_minimal_region_scope_and_root_task(env):
    out = run(env.skills.run_do("dig_block", {"x": 0, "y": 65, "z": 0}, requester="u1"))
    assert "已挖掉方块 0,64,0" in out and "动作 dig_block 成功" not in out
    call = [c for c in env.client.calls if c[0] == "l2_run"][-1]
    assert call == ("l2_run", "dig_block", {"x": 0, "y": 65, "z": 0}, {
        "regions": [{"id": "yard", "min": {"x": -2.0, "y": 63.0, "z": -2.0}, "max": {"x": 2.0, "y": 67.0, "z": 2.0}}],
    }, 60000)
    tasks = env.mgr.list_tasks()
    assert len(tasks) == 1
    row = tasks[0]
    assert row["status"] == "completed" and row["action_scope"] == "l2:dig_block"
    assert row["skill_version"] == SKILL_VERSIONS["l2"] and row["intent_emitted"] == 1
    assert row["last_verified_step"] == "intent:l2.dig_block"
    kinds = [r["kind"] for r in env.audit.records]
    assert "character.l2.started" in kinds and "character.l2.completed" in kinds

    # 只落在更大区域 home_yard 的坐标，只下发 home_yard
    run(env.skills.run_do("place_block", {"x": 3, "y": 64, "z": 3, "item": "dirt"}))
    call = [c for c in env.client.calls if c[0] == "l2_run"][-1]
    assert call[2]["item"] == "dirt"
    assert call[3] == {
        "regions": [{"id": "home_yard", "min": {"x": -4.0, "y": 63.0, "z": -4.0}, "max": {"x": 4.0, "y": 67.0, "z": 4.0}}],
    }


def test_blacklist_mode_l2_point_allows_outside_and_rejects_forbidden(env):
    env.skills.config = make_cfg(regions=TASK_REGIONS, places=TASK_PLACES, regions_whitelist=False)

    out = run(env.skills.run_do("dig_block", {"x": 10, "y": 64, "z": 10}))
    assert "已挖掉方块 0,64,0" in out
    call = [c for c in env.client.calls if c[0] == "l2_run"][-1]
    assert call[3] == {
        "regions": [{"id": "blacklist_point", "min": {"x": 10.0, "y": 64.0, "z": 10.0}, "max": {"x": 10.0, "y": 64.0, "z": 10.0}}],
    }

    before = len(env.client.calls)
    out = run(env.skills.run_do("dig_block", {"x": 0, "y": 64, "z": 0}))
    assert "位于禁区" in out and "黑名单模式" in out and "yard" in out
    assert not [c for c in env.client.calls[before:] if c[0] == "l2_run"]


def test_run_do_l2_rejects_bad_input_out_of_region_and_unknown_action(env):
    before_calls = len(env.client.calls)
    out = run(env.skills.run_do("dig_block", {"x": 20, "y": 64, "z": 0}))
    assert "不在已登记授权区域内" in out and "yard" in out
    assert not [c for c in env.client.calls[before_calls:] if c[0] == "l2_run"]
    assert env.mgr.list_tasks() == []

    assert "需要 x/y/z 坐标" in run(env.skills.run_do("dig_block", {"x": 1, "y": 64}))
    assert "需要 x/y/z 坐标" in run(env.skills.run_do("open", {"x": "1", "y": 64, "z": 0}))
    assert "不在已登记授权区域内" in run(
        env.skills.run_do("craft", {"item": "stick", "station": {"x": 20, "y": 64, "z": 0}})
    )
    assert "station 必须是" in run(env.skills.run_do("craft", {"item": "stick", "station": "here"}))
    out = run(env.skills.run_do("craft", {"item": "stick", "station": {"x": 1, "y": 64, "z": 1}}))
    assert "已挖掉方块 0,64,0" in out
    call = [c for c in env.client.calls if c[0] == "l2_run"][-1]
    assert call[3]["regions"][0]["id"] == "yard"
    run(env.skills.run_do("craft", {"item": "stick"}))
    assert [c for c in env.client.calls if c[0] == "l2_run"][-1][3] is None

    assert "这个动作/任务名我不认识" in run(env.skills.run_do("Bad Name", {}))
    assert "参数格式不对" in run(env.skills.run_do("dig_block", ["x"]))
    assert "参数太多了" in run(env.skills.run_do("dig_block", {"x": 0, "pad": "x" * 2400}))
    unknown = run(env.skills.run_do("fly", {}))
    assert "未知基本动作 fly" in unknown
    assert "可用角色动作" in unknown and "say" in unknown and "follow" in unknown


def test_run_do_go_to_resolves_place_and_checks_distance(env):
    env.client.l2_run_result = {
        "ok": True, "action": "go_to", "status": "succeeded", "summary": "已到达 3,64,4",
        "reason": None, "at": 1, "data": {"moved": {"x": 3.0, "y": 64.0, "z": 4.0}},
    }
    out = run(env.skills.run_do("go_to", {"place": "station"}))
    assert "已到达 3,64,4" in out and "动作 go_to 成功" not in out
    call = [c for c in env.client.calls if c[0] == "l2_run"][-1]
    assert call[1] == "go_to"
    assert call[2] == {"x": 3.0, "y": 64.0, "z": 4.0, "range": 2}
    assert call[3] is None and call[4] == 65000

    run(env.skills.run_do("go_to", {"x": 1, "y": 64, "z": 2}))
    call = [c for c in env.client.calls if c[0] == "l2_run"][-1]
    assert call[2] == {"x": 1, "y": 64, "z": 2}

    assert "只能提供一种" in run(env.skills.run_do("go_to", {"place": "station", "x": 1, "y": 64, "z": 1}))
    assert "未登记地点 ghost" in run(env.skills.run_do("go_to", {"place": "ghost"}))
    before = len([c for c in env.client.calls if c[0] == "l2_run"])
    assert "距离超过上限" in run(env.skills.run_do("go_to", {"x": 500, "y": 64, "z": 0}))
    assert "需要 x/y/z 坐标或 place" in run(env.skills.run_do("go_to", {}))
    assert "range 必须为非负整数" in run(env.skills.run_do("go_to", {"x": 1, "y": 64, "z": 2, "range": -1}))
    assert len([c for c in env.client.calls if c[0] == "l2_run"]) == before


def test_run_do_serializes_world_changing_actions_and_observe_skips_slot(env):
    active = env.mgr.submit(task_id="busy", source="user", requester="u", goal="g", action_scope="task")
    assert active.ok
    out = run(env.skills.run_do("dig_block", {"x": 0, "y": 64, "z": 0}))
    assert "拒绝" in out and "正在执行其他任务" in out
    assert not [c for c in env.client.calls if c[0] == "l2_run"]

    env.client.l2_run_result = {
        "ok": True, "action": "observe", "status": "succeeded", "summary": "观察到 0 个附近实体",
        "reason": None, "at": 1,
        "data": {"status": connected_status(1.0, 64.0, 2.0), "inventory": {"items": [], "total_count": 0}, "entities": []},
    }
    out = run(env.skills.run_do("observe", {"radius": 4}))
    assert "角色状态" in out and "背包" in out and "附近实体（半径 4 格）" in out
    assert len(env.mgr.list_tasks()) == 1


def _only_new_task(env, before: set[str]) -> dict:
    rows = [t for t in env.mgr.list_tasks() if t["task_id"] not in before]
    assert len(rows) == 1, rows
    return rows[0]


def test_run_do_maps_failed_receipt_and_unknown_outcomes(env):
    env.client.l2_run_result = {
        "ok": False, "action": "dig_block", "status": "failed", "summary": "dig_block 失败: protected_block",
        "reason": "protected_block", "at": 1,
        "data": {"detail": "受保护方块不能破坏: bedrock", "code": "protected_block"},
    }
    before = {t["task_id"] for t in env.mgr.list_tasks()}
    out = run(env.skills.run_do("dig_block", {"x": 0, "y": 64, "z": 0}))
    assert "没做成" in out and "目标方块受保护" in out
    assert "受保护方块不能破坏" not in out and "内部提示" not in out
    row = _only_new_task(env, before)
    assert row["status"] == "failed" and row["reason"] == "protected_block"
    assert any(r.get("detail") == "受保护方块不能破坏: bedrock" for r in env.audit.records)

    before = {t["task_id"] for t in env.mgr.list_tasks()}
    env.client.l2_run_exc = PlayerClientTimeout("slow")
    out = run(env.skills.run_do("dig_block", {"x": 0, "y": 64, "z": 0}))
    assert "结果不确定" in out and "没有重发" in out
    assert _only_new_task(env, before)["status"] == "unknown_result"
    assert env.skills.stop() == "已叫停。"
    env.client.l2_run_exc = None

    before = {t["task_id"] for t in env.mgr.list_tasks()}
    env.client.l2_run_exc = PlayerClientUnavailable("down")
    out = run(env.skills.run_do("place_block", {"x": 0, "y": 64, "z": 0, "item": "dirt"}))
    assert "结果不确定" in out
    assert _only_new_task(env, before)["status"] == "unknown_result"
    env.skills.stop()
    env.client.l2_run_exc = None

    before = {t["task_id"] for t in env.mgr.list_tasks()}
    env.client.l2_run_exc = PlayerClientError("unknown_action")
    out = run(env.skills.run_do("dig_block", {"x": 0, "y": 64, "z": 0}))
    assert "没做成" in out and "被拒绝" in out and "unknown_action" not in out
    assert _only_new_task(env, before)["status"] == "failed"
    env.client.l2_run_exc = None

    # 写类动作收到 timeout 回执 → 记结果未知而不是确定失败
    env.client.l2_run_result = {
        "ok": False, "action": "dig_block", "status": "failed", "summary": "dig_block 被中断",
        "reason": "timeout", "at": 1, "data": {"detail": "原语超时"},
    }
    before = {t["task_id"] for t in env.mgr.list_tasks()}
    out = run(env.skills.run_do("dig_block", {"x": 0, "y": 64, "z": 0}))
    assert "结果不确定" in out
    assert _only_new_task(env, before)["status"] == "unknown_result"
    env.skills.stop()


def test_run_do_go_to_timeout_receipt_uses_position_verification(env):
    env.client.l2_run_result = {
        "ok": False, "action": "go_to", "status": "failed", "summary": "go_to 被中断",
        "reason": "timeout", "at": 1, "data": {},
    }
    before = {t["task_id"] for t in env.mgr.list_tasks()}
    out = run(env.skills.run_do("go_to", {"x": 0, "y": 111, "z": 0}))
    assert "我核对过了：已经到目标附近了" in out
    assert _only_new_task(env, before)["status"] == "completed"

    before = {t["task_id"] for t in env.mgr.list_tasks()}
    out = run(env.skills.run_do("go_to", {"x": 0, "y": 64, "z": 0}))
    assert "我核对过了：还没到目标" in out
    assert _only_new_task(env, before)["status"] == "paused"
    env.skills.stop()

    env.client.l2_run_result = {
        "ok": False, "action": "go_to", "status": "failed", "summary": "go_to 失败: no_path",
        "reason": "no_path", "at": 1, "data": {"detail": "没有可行路径"},
    }
    before = {t["task_id"] for t in env.mgr.list_tasks()}
    out = run(env.skills.run_do("go_to", {"x": 0, "y": 64, "z": 0}))
    assert "没做成" in out and "没有可行路径" in out
    assert _only_new_task(env, before)["status"] == "failed"


def _observe_payload(**data):
    base = {
        "status": connected_status(1.0, 64.0, 2.0),
        "inventory": {"items": [], "total_count": 0, "held_item": None, "held_slot": 0, "equipment": {}},
        "entities": [],
    }
    base.update(data)
    return {
        "ok": True, "action": "observe", "status": "succeeded", "summary": "观察到 0 个附近实体",
        "reason": None, "at": 1, "data": base,
    }


def test_observe_renders_near_blocks_landmarks_and_block_filter(env):
    env.client.l2_run_result = _observe_payload(
        near={"below": "grass_block", "legs": "air", "head": "air"},
        visible_blocks=[
            {"name": "oak_log", "count": 2, "nearest": 2.6},
            {"name": "stone", "count": 12, "nearest": 0.9},
        ],
        visible_kinds=2,
        landmarks=["tree", "water", "crafting_table"],
        entities=[{"name": "cow", "distance": 3.5, "health": 10}],
        truncated=False,
    )
    out = run(env.skills.observe(6))
    assert "脚边：下 grass_block，腿 air，头 air" in out
    assert "可见方块（半径 6 格，共 2 种）：oak_log ×2（最近 2.6 格）；stone ×12（最近 0.9 格）" in out
    assert "附近地标（32 格内）：树、水、工作台" in out
    assert "- cow 距离 3.5 格（生命 10）" in out
    assert len(out.splitlines()) <= 22
    audit = env.audit.records[-1]
    assert audit["kind"] == "character.observe" and audit["block_kinds"] == 2 and audit["truncated"] is False

    out = run(env.skills.observe(8, block="Oak_Log"))
    call = [c for c in env.client.calls if c[0] == "l2_run"][-1]
    assert call == ("l2_run", "observe", {"radius": 8.0, "block": "oak_log"}, None, 15000)
    assert "只看 oak_log" in out

    env.client.l2_run_result = _observe_payload(
        visible_blocks=[{
            "name": "chest", "count": 2, "nearest": 2.2,
            "positions": [
                {"x": -288, "y": 64, "z": 349, "distance": 2.2},
                {"x": -290, "y": 64, "z": 352, "distance": 4.0},
                {"x": -291, "y": 63, "z": 350, "distance": 5.1},
                {"x": -293, "y": 64, "z": 347, "distance": 8.0},
            ],
        }],
        visible_kinds=1,
    )
    out = run(env.skills.observe(16, block="chest"))
    assert "chest ×2（最近 2.2 格；最近坐标 (-288,64,349)、(-290,64,352)、(-291,63,350)）" in out
    assert "-293,64,347" not in out

    for bad in ("oak log", "x" * 65, 123, ["oak_log"]):
        assert "拒绝" in run(env.skills.observe(6, block=bad))


def test_observe_limits_blocks_items_entities_and_marks_truncated(env):
    blocks = [{"name": f"block_{i}", "count": i + 1, "nearest": float(i)} for i in range(16)]
    items = [{"name": f"item_{i}", "count": i + 1, "slot": 9 + i} for i in range(20)]
    env.client.l2_run_result = _observe_payload(
        near={"below": "stone", "legs": "air", "head": "air"},
        visible_blocks=blocks,
        visible_kinds=16,
        landmarks=["tree"],
        entities=[{"name": f"mob_{i}", "distance": float(i + 1)} for i in range(20)],
        inventory={
            "items": items, "total_count": 210,
            "held_item": {"name": "item_0", "count": 1}, "held_slot": 0, "equipment": {},
        },
        truncated=True,
    )
    out = run(env.skills.observe(6))
    lines = out.splitlines()
    assert len(lines) <= 22 and len(out) <= 1200
    assert "block_7 ×8" in out and "block_8 ×9" not in out
    assert "…共 16 种" in out
    assert "item_11 ×12" in out and "item_12 ×13" not in out
    assert "…共 20 种" in out
    assert "mob_7 距离 8.0 格" in out and "mob_8" not in out
    assert "…共 20 个" in out
    assert "部分内容超出上限" in out
    audit = env.audit.records[-1]
    assert audit["block_kinds"] == 16 and audit["truncated"] is True and audit["entities"] == 20


def test_observe_text_char_budgets_for_empty_and_full_inventory(env):
    env.client.l2_run_result = _observe_payload(
        near={"below": "stone", "legs": "air", "head": "air"},
        visible_blocks=[{"name": "stone", "count": 12, "nearest": 0.9}, {"name": "oak_log", "count": 2, "nearest": 2.6}],
        visible_kinds=2,
        landmarks=["tree", "water"],
    )
    empty = run(env.skills.observe(6))
    assert len(empty) <= 500 and len(empty.splitlines()) <= 22

    names = [
        "cobblestone", "oak_planks", "oak_log", "stick", "coal", "torch",
        "iron_pickaxe", "bread", "dirt", "gravel", "sand", "glass",
    ]
    items = [{"name": name, "count": 64, "slot": 9 + i} for i, name in enumerate(names)]
    env.client.l2_run_result = _observe_payload(
        near={"below": "stone", "legs": "air", "head": "air"},
        visible_blocks=[{"name": "stone", "count": 12, "nearest": 0.9}],
        visible_kinds=1,
        landmarks=["tree"],
        inventory={
            "items": items, "total_count": 768,
            "held_item": {"name": "iron_pickaxe", "count": 1}, "held_slot": 0,
            "equipment": {"head": None, "torso": None, "legs": None, "feet": None, "offhand": None},
        },
        entities=[{"name": "cow", "distance": 4.0, "health": 10}],
    )
    full = run(env.skills.observe(6))
    assert len(full) <= 700 and len(full.splitlines()) <= 22
    assert "cobblestone ×64" in full and "glass ×64" in full
    assert "…共" not in full


def test_observe_text_clamped_for_pathological_input(env):
    blocks = [{"name": "b" * 60, "count": 999, "nearest": 1.0} for _ in range(16)]
    entities = [{"name": "e" * 60, "distance": 1.0, "health": 20} for _ in range(40)]
    items = [{"name": "i" * 60, "count": 64, "slot": 9} for _ in range(40)]
    env.client.l2_run_result = _observe_payload(
        near={"below": "stone", "legs": "air", "head": "air"},
        visible_blocks=blocks, visible_kinds=16, landmarks=["tree"],
        entities=entities,
        inventory={
            "items": items, "total_count": 2560,
            "held_item": {"name": "i" * 60, "count": 1}, "held_slot": 0, "equipment": {},
        },
        truncated=True,
    )
    out = run(env.skills.observe(6))
    assert len(out) <= 1200 and len(out.splitlines()) <= 22


def test_observe_formats_status_inventory_and_entities_without_root_task(env):
    env.client.l2_run_result = {
        "ok": True, "action": "observe", "status": "succeeded", "summary": "观察到 2 个附近实体",
        "reason": None, "at": 1,
        "data": {
            "status": connected_status(1.0, 64.0, 2.0),
            "inventory": {
                "items": [{"name": "bread", "count": 3}], "total_count": 3,
                "held_item": None, "held_slot": 0, "equipment": {},
            },
            "entities": [{"name": "zombie", "distance": 4.5, "health": 20}, {"name": "cow", "distance": 9.0}],
        },
    }
    out = run(env.skills.observe(8))
    assert "坐标：(1.00, 64.00, 2.00)" in out
    assert "背包共 3 件物品" in out
    assert "附近实体（半径 8 格）：2 个" in out
    assert "zombie 距离 4.5 格（生命 20）" in out and "cow 距离 9.0 格" in out
    call = [c for c in env.client.calls if c[0] == "l2_run"][-1]
    assert call == ("l2_run", "observe", {"radius": 8.0}, None, 15000)
    assert env.mgr.list_tasks() == []
    assert any(r["kind"] == "character.observe" for r in env.audit.records)

    for bad in (0, -1, 33, "far"):
        assert "拒绝" in run(env.skills.observe(bad))
    env.client.l2_run_result = {
        "ok": False, "action": "observe", "status": "failed", "summary": "observe 失败: not_connected",
        "reason": "not_connected", "at": 1, "data": {},
    }
    assert "观察失败：角色未连接" in run(env.skills.observe())
    env.client.l2_run_exc = PlayerClientTimeout("slow")
    assert "观察超时" in run(env.skills.observe())


def test_run_do_dispatches_registered_tasks_and_rejects_unknown_task(env):
    out = run(env.skills.run_do("woodcut.gather", {"region": "yard", "count": 1}, requester="u1"))
    assert "开始做砍树" in out
    call = [c for c in env.client.calls if c[0] == "task_run"][-1]
    assert call[2] == "woodcut.gather" and call[4] == {
        "regions": [{"id": "yard", "min": {"x": -2.0, "y": 63.0, "z": -2.0}, "max": {"x": 2.0, "y": 67.0, "z": 2.0}}],
    }
    env.skills.stop()

    before = len(env.mgr.list_tasks())
    out = run(env.skills.run_do("mine.collect", {"region": "yard"}))
    assert "未注册或未启用的任务 mine.collect" in out and "woodcut.gather" in out
    assert len(env.mgr.list_tasks()) == before


HOME_YARD_SCOPE = {
    "regions": [
        {"id": "home_yard", "min": {"x": -4.0, "y": 63.0, "z": -4.0}, "max": {"x": 4.0, "y": 67.0, "z": 4.0}},
    ]
}
STATION_SCOPE = {"id": "station", "x": 3.0, "y": 64.0, "z": 4.0, "range": 2}


def test_build_structure_anchor_resolves_place_scope_inside_region(env):
    # 地点型 anchor：region 与 anchor 都进 scope，后端据此同时拿到区域与锚点
    out = run(env.skills.submit_task(
        "build.structure",
        {"region": "home_yard", "anchor": "station", "shape": "wall", "width": 3, "height": 2, "length": 1},
        task_id="bs1",
        requester="u1",
    ))
    assert "开始做建造" in out
    call = [c for c in env.client.calls if c[0] == "task_run"][-1]
    assert call[4] == {"regions": HOME_YARD_SCOPE["regions"], "places": [STATION_SCOPE]}

    # 审计里 params 是规范化 JSON（键排序、无空格），scope 只留 id
    params = '{"anchor":"station","height":2,"length":1,"region":"home_yard","shape":"wall","width":3}'
    started = next(r for r in env.audit.records if r["kind"] == "character.task.started")
    accepted = next(r for r in env.audit.records if r["kind"] == "character.task.accepted")
    assert started["params"] == params
    assert started["scope"] == {"regions": ["home_yard"], "places": ["station"]}
    assert started["task"] == "build.structure" and started["task_id"] == "bs1"
    assert accepted["params"] == params and accepted["scope"] == started["scope"]
    assert accepted["run_id"] == "bs1"
    assert env.skills.stop("bs1") == "已叫停。"

    # center/corner 是相对区域的位置，不额外申请地点授权
    for anchor in ("center", "corner"):
        tid = f"bs-{anchor}"
        out = run(env.skills.submit_task(
            "build.structure",
            {"region": "home_yard", "anchor": anchor, "shape": "tower", "width": 2, "height": 3, "length": 2},
            task_id=tid,
        ))
        assert "开始做建造" in out
        call = [c for c in env.client.calls if c[0] == "task_run"][-1]
        assert call[4] == {"regions": HOME_YARD_SCOPE["regions"]}
        assert env.skills.stop(tid) == "已叫停。"


def test_build_structure_anchor_rejects_unregistered_bad_type_and_outside_region(env):
    before = len(env.mgr.list_tasks())

    out = run(env.skills.submit_task("build.structure", {"region": "home_yard", "anchor": "ghost"}, task_id="bs3"))
    assert "未登记地点 ghost" in out and "station" in out
    assert env.mgr.get("bs3") is None

    out = run(env.skills.submit_task("build.structure", {"region": "home_yard", "anchor": 123}, task_id="bs4"))
    assert "anchor 必须是 center / corner 或登记地点 ID" in out
    assert env.mgr.get("bs4") is None

    # station 在 home_yard 内、但在更小的 yard 之外
    out = run(env.skills.submit_task("build.structure", {"region": "yard", "anchor": "station"}, task_id="bs5"))
    assert "锚点地点 station 不在区域 yard 内" in out
    assert env.mgr.get("bs5") is None

    assert len(env.mgr.list_tasks()) == before
    assert not [c for c in env.client.calls if c[0] == "task_run"]


def test_task_status_audits_finished_with_reason_and_progress(env):
    run(env.skills.submit_task("woodcut.gather", {"region": "home_yard", "count": 2}, task_id="ts1"))
    env.client.task_status_result = {
        "runs": [{
            "run_id": "ts1", "state": "finished", "result_status": "succeeded",
            "result_reason": None, "progress": {"done": 2, "total": 2},
        }],
        "active": None,
        "suspended": [],
    }
    out = run(env.skills.task_status("ts1"))
    assert "正在做的事：砍树（已完成）" in out
    rec = env.audit.records[-1]
    assert rec["kind"] == "character.task.finished"
    assert rec["task_id"] == "ts1" and rec["run_id"] == "ts1"
    assert rec["task"] == "woodcut.gather"
    assert rec["status"] == "succeeded" and rec["reason"] == ""
    assert rec["progress"] == {"done": 2, "total": 2}

    # 没有 result_reason 时，reason 取 cancelled 字段
    run(env.skills.submit_task("terrain.flatten", {"region": "yard"}, task_id="ts2"))
    env.client.task_status_result = {
        "runs": [{
            "run_id": "ts2", "state": "finished", "result_status": "cancelled",
            "cancelled": "user_cancel", "progress": {"done": 0, "total": 4},
        }],
        "active": None,
        "suspended": [],
    }
    out = run(env.skills.task_status("ts2"))
    assert "正在做的事：整平（已叫停）" in out and "执行失败" in out
    assert "user_cancel" not in out and "stopped" not in out and "ts2" not in out
    rec = env.audit.records[-1]
    assert rec["kind"] == "character.task.finished" and rec["task_id"] == "ts2"
    assert rec["status"] == "cancelled" and rec["reason"] == "user_cancel"
    assert rec["progress"] == {"done": 0, "total": 4}


def test_task_catalog_renders_enum_and_optional_params(env):
    env.client.task_catalog_result = {
        "tasks": [{
            "name": "terrain.flatten", "title": "整平",
            "params": {
                "region": "region_id", "height": "int?", "fill": "block_id?",
                "option": "enum:auto|gravel|sponge|hand?", "dry_run": "bool?",
            },
        }]
    }
    text = run(env.skills.task_catalog())
    assert "region:region_id" in text
    assert "height:int（可选）" in text
    assert "option:可选 auto/gravel/sponge/hand（可选）" in text
    assert "dry_run:true/false（可选）" in text
    assert "mc_task(action=status)" in text


def test_task_status_shows_dry_run_quote(env):
    run(env.skills.submit_task("terrain.flatten", {"region": "yard"}, task_id="tq1"))
    env.client.task_status_result = {
        "runs": [{
            "run_id": "tq1", "state": "finished", "result_status": "succeeded",
            "result_data": {
                "dry_run": True, "walking_y": 63, "cut_cells": 9, "fill_cells": 2,
                "water": {"total": 4, "max_depth": 2},
                "recommended": "gravel", "closest": "gravel",
                "quote_text": "gravel(砂砾): dirt 2/2 [可开工]\nhand(手填): dirt 2/2 [可开工]",
            },
        }],
        "active": None,
        "suspended": [],
    }
    out = run(env.skills.task_status("tq1"))
    assert "正在做的事：整平（已完成）" in out
    assert "completed" not in out
    assert "勘察（未施工）" in out and "待挖 9 格" in out and "水格 4（最深 2 格）" in out
    assert "备货报价：" in out and "gravel(砂砾): dirt 2/2 [可开工]" in out
    assert "推荐方案：gravel" in out


def test_task_status_missing_materials_shows_gap_quote_and_hint(env):
    run(env.skills.submit_task("terrain.flatten", {"region": "yard"}, task_id="tq2"))
    env.client.task_status_result = {
        "runs": [{
            "run_id": "tq2", "state": "finished", "result_status": "blocked",
            "result_reason": "missing_materials",
            "result_data": {
                "option": None,
                "missing": [{"item": "dirt", "need": 2, "have": 0, "shortfall": 2}],
                "recommended": None, "closest": "hand",
                "quote_text": "gravel(砂砾): dirt 0/2(缺 2)\nhand(手填): dirt 0/2(缺 2)",
            },
        }],
        "active": None,
        "suspended": [],
    }
    out = run(env.skills.task_status("tq2"))
    assert "正在做的事：整平（已暂停）" in out and "缺少材料" in out
    assert "missing_materials" not in out and "paused" not in out
    assert "缺口：dirt 缺 2（有 0，需 2）" in out
    assert "备货报价：" in out and "dirt 0/2(缺 2)" in out
    assert "推荐方案：无（都缺料）" in out
    assert "dry_run=true" in out and "option" in out
    # 再次查询（任务已暂停）仍能看到报价与缺口，不重复回写状态
    again = run(env.skills.task_status("tq2"))
    assert "备货报价" in again and "缺口：dirt 缺 2" in again
    assert again.count("已暂停") == 1


def test_submit_task_dry_run_waits_for_quote(env):
    env.client.task_status_result = {
        "runs": [{
            "run_id": "td1", "state": "finished", "result_status": "succeeded",
            "result_data": {
                "dry_run": True, "walking_y": 63, "cut_cells": 3, "fill_cells": 1,
                "water": {"total": 0, "max_depth": 0},
                "recommended": "hand", "closest": "hand",
                "quote_text": "hand(手填): dirt 1/1 [可开工]",
            },
        }],
        "active": None,
        "suspended": [],
    }
    out = run(env.skills.submit_task("terrain.flatten", {"region": "yard", "dry_run": True}, task_id="td1"))
    assert "整平做完了" in out and "completed" not in out
    assert "勘察（未施工）" in out and "备货报价" in out and "hand(手填): dirt 1/1 [可开工]" in out
    call = [c for c in env.client.calls if c[0] == "task_run"][-1]
    assert call[3] == {"region": "yard", "dry_run": True}
    assert env.mgr.get("td1")["status"] == "completed"


# ---------------------------------------------------------------- material_request / suspended / needs 只读展示
def test_format_task_result_data_renders_material_request_summary():
    from mcagent.skills import format_task_result_data

    summary = "整平缺 dirt 2 个，可备料 gravel/hand 或换方案"
    data = {
        "missing": [{"item": "dirt", "need": 2, "have": 0, "shortfall": 2}],
        "recommended": None,
        "closest": "hand",
        "quote_text": "gravel(砂砾): dirt 0/2(缺 2)\nhand(手填): dirt 0/2(缺 2)",
        "material_request": {
            "summary": summary,
            "items": [{"item": "dirt", "need": 2, "have": 0, "shortfall": 2}],
            "options": ["gravel", "hand"],
            "quote_text": "gravel(砂砾): dirt 0/2(缺 2)\nhand(手填): dirt 0/2(缺 2)",
        },
    }
    out = format_task_result_data(data, "missing_materials")
    assert summary in out
    # summary 未覆盖的缺口与报价仍保留
    assert "缺口：dirt 缺 2（有 0，需 2）" in out
    assert "备货报价：" in out and "gravel(砂砾): dirt 0/2(缺 2)" in out
    assert "推荐方案：无（都缺料）；缺口最少：hand" in out


def test_format_task_result_data_summary_dedupes_gap_and_quote_and_keeps_truncation():
    from mcagent.skills import TASK_RESULT_MAX_CHARS, format_task_result_data

    summary = (
        "整平缺料：dirt 缺 2（有 0，需 2）；备货报价：gravel(砂砾): dirt 0/2(缺 2)；"
        "hand(手填): dirt 0/2(缺 2)"
    )
    data = {
        "missing": [{"item": "dirt", "need": 2, "have": 0, "shortfall": 2}],
        "recommended": "gravel",
        "closest": "gravel",
        "quote_text": "gravel(砂砾): dirt 0/2(缺 2)\nhand(手填): dirt 0/2(缺 2)",
        "material_request": {"summary": summary, "quote_text": "gravel(砂砾): dirt 0/2(缺 2)\nhand(手填): dirt 0/2(缺 2)"},
    }
    out = format_task_result_data(data, "missing_materials")
    assert out.startswith(summary)
    # 已被 summary 覆盖的缺口/报价行不重复堆叠
    assert out.count("缺口：") == 0
    assert out.count("备货报价：") == 1
    assert out.count("gravel(砂砾): dirt 0/2(缺 2)") == 1
    assert "推荐方案：gravel" in out

    # 超长 summary 仍按 900 字截断
    long_summary = "缺料" * 600
    out2 = format_task_result_data({"material_request": {"summary": long_summary}}, "missing_materials")
    assert len(out2) <= TASK_RESULT_MAX_CHARS and out2.endswith("…")


def test_format_task_result_data_without_material_request_is_unchanged():
    from mcagent.skills import format_task_result_data

    data = {
        "missing": [{"item": "dirt", "need": 2, "have": 0, "shortfall": 2}],
        "recommended": None,
        "closest": "hand",
        "quote_text": "hand(手填): dirt 0/2(缺 2)",
    }
    expected = (
        "缺口：dirt 缺 2（有 0，需 2）\n"
        "备货报价：\nhand(手填): dirt 0/2(缺 2)\n"
        "推荐方案：无（都缺料）；缺口最少：hand\n"
        "可按报价告知用户备料，或用 option 换方案后重新提交；dry_run=true 只勘察不施工。"
    )
    assert format_task_result_data(data, "missing_materials") == expected
    # summary 空白等同于没有 summary
    assert format_task_result_data({"material_request": {"summary": "   "}}, "") == ""
    assert format_task_result_data({"quote_text": "hand(手填): dirt 1/1 [可开工]"}, "") == (
        "备货报价：\nhand(手填): dirt 1/1 [可开工]"
    )


def test_task_status_notes_suspended_by_self_defense(env):
    run(env.skills.submit_task("terrain.flatten", {"region": "yard"}, task_id="ts-susp"))
    env.client.task_status_result = {
        "runs": [{"run_id": "ts-susp", "task": "terrain.flatten", "state": "suspended", "attempts": 1, "preempted": 0}],
        "active": None,
        "suspended": [{
            "run_id": "ts-susp", "task": "terrain.flatten", "state": "suspended", "attempts": 1, "preempted": 0,
        }],
        "needs": [],
    }
    out = run(env.skills.task_status("ts-susp"))
    assert "被自保反射暂停（威胁解除后自动恢复）" in out
    assert "已从自保抢占恢复" not in out
    # 任一 suspended 条目 state=='suspended' 也触发提示
    env.client.task_status_result = {
        "runs": [{"run_id": "ts-susp", "state": "suspended"}],
        "active": None,
        "suspended": [{"run_id": "other-run", "task": "x", "state": "suspended", "attempts": 1, "preempted": 0}],
        "needs": [],
    }
    assert "被自保反射暂停（威胁解除后自动恢复）" in run(env.skills.task_status("ts-susp"))


def test_task_status_notes_recovery_from_self_defense_preemption(env):
    run(env.skills.submit_task("woodcut.gather", {"region": "yard"}, task_id="ts-rec"))
    env.client.task_status_result = {
        "runs": [{"run_id": "ts-rec", "state": "running", "attempts": 2, "preempted": 1}],
        "active": "ts-rec",
        "suspended": [],
        "needs": [],
    }
    out = run(env.skills.task_status("ts-rec"))
    assert "已从自保抢占恢复（第 2 次尝试）" in out
    assert "被自保反射暂停" not in out

    # attempts==1 或 preempted==0 不提示
    env.client.task_status_result = {
        "runs": [{"run_id": "ts-rec", "state": "running", "attempts": 1, "preempted": 1}],
        "active": "ts-rec", "suspended": [], "needs": [],
    }
    assert "已从自保抢占恢复" not in run(env.skills.task_status("ts-rec"))
    env.client.task_status_result = {
        "runs": [{"run_id": "ts-rec", "state": "running", "attempts": 3, "preempted": 0}],
        "active": "ts-rec", "suspended": [], "needs": [],
    }
    assert "已从自保抢占恢复" not in run(env.skills.task_status("ts-rec"))

    # finished 的 run 也提示恢复
    env.client.task_status_result = {
        "runs": [{
            "run_id": "ts-rec", "state": "finished", "result_status": "succeeded",
            "attempts": 3, "preempted": 2,
        }],
        "active": None, "suspended": [], "needs": [],
    }
    out = run(env.skills.task_status("ts-rec"))
    assert "正在做的事：砍树（已完成）" in out
    assert "已从自保抢占恢复（第 3 次尝试）" in out


def test_task_status_appends_pending_needs_summary_max_three(env):
    run(env.skills.submit_task("woodcut.gather", {"region": "yard"}, task_id="ts-needs"))
    env.client.task_status_result = {
        "runs": [{"run_id": "ts-needs", "state": "finished", "result_status": "blocked", "result_reason": "missing_materials"}],
        "active": None,
        "suspended": [],
        "needs": [
            {"summary": "缺料一：缺 dirt 2"},
            {"summary": "缺料二：缺 cobblestone 4"},
            {"summary": "缺料三：缺 stick 1"},
            {"summary": "缺料四：缺 glass 8"},
        ],
    }
    out = run(env.skills.task_status("ts-needs"))
    assert "缺料一：缺 dirt 2" in out and "缺料三：缺 stick 1" in out
    assert "缺料四：缺 glass 8" not in out
    assert "待处理缺料：" in out

    # 兼容嵌套 request.summary 与空白摘要
    env.client.task_status_result = {
        "runs": [{"run_id": "ts-needs", "state": "finished", "result_status": "blocked", "result_reason": "missing_materials"}],
        "active": None,
        "suspended": [],
        "needs": [{"summary": "  "}, {"request": {"summary": "嵌套缺料摘要"}}],
    }
    assert "嵌套缺料摘要" in run(env.skills.task_status("ts-needs"))


def test_task_status_without_new_fields_output_is_unchanged(env):
    run(env.skills.submit_task("woodcut.gather", {"region": "yard"}, task_id="ts-plain"))
    env.client.task_status_result = {
        "runs": [{"run_id": "ts-plain", "state": "finished", "result_status": "succeeded"}],
        "active": None,
        "suspended": [],
    }
    out = run(env.skills.task_status("ts-plain"))
    assert out == "正在做的事：砍树（已完成）；步骤：intent:task_run"
    assert "被自保反射暂停" not in out and "已从自保抢占恢复" not in out and "待处理缺料" not in out

    # 既有「后端未找到该运行」note 保留，且仍可附带 needs 摘要
    run(env.skills.submit_task("mine.collect", {}, task_id="ts-missing"))
    env.client.task_status_result = {
        "runs": [], "active": None, "suspended": [], "needs": [{"summary": "缺料摘要"}],
    }
    out = run(env.skills.task_status("ts-missing"))
    assert "没查到这件事的最新进度" in out and "不会自动重做" in out
    assert "缺料摘要" in out
    # 只读展示：不触发任何 ack/取消等写动作
    assert {c[0] for c in env.client.calls} <= {"task_run", "task_status", "status"}



def test_coordinate_region_and_place_resolve_to_custom_scope(env):
    # 坐标区域落在已登记授权区域内：生成 custom_region_1，发给侧车的参数改写为该项 id
    out = run(env.skills.submit_task(
        "terrain.flatten",
        {"region": {"min": [0, 63, 0], "max": [4, 67, 4]}},
        task_id="tf-coord",
        requester="u1",
    ))
    assert "开始做整平" in out
    call = [c for c in env.client.calls if c[0] == "task_run"][-1]
    assert call[3] == {"region": "custom_region_1"}
    assert call[4] == {"regions": [{
        "id": "custom_region_1",
        "min": {"x": 0.0, "y": 63.0, "z": 0.0},
        "max": {"x": 4.0, "y": 67.0, "z": 4.0},
    }]}
    # 审计保留模型传入的原始坐标参数
    started = next(r for r in env.audit.records if r["kind"] == "character.task.started")
    assert started["params"] == '{"region":{"max":[4,67,4],"min":[0,63,0]}}'
    assert env.skills.stop("tf-coord") == "已叫停。"

    # 字符串坐标形式
    out = run(env.skills.submit_task(
        "woodcut.gather",
        {"region": "-2,63,-2,2,67,2", "count": 1},
        task_id="wc-coord",
    ))
    assert "开始做砍树" in out
    call = [c for c in env.client.calls if c[0] == "task_run"][-1]
    assert call[3]["region"] == "custom_region_1"
    assert call[4]["regions"][0]["min"] == {"x": -2.0, "y": 63.0, "z": -2.0}
    env.skills.stop("wc-coord")

    # center + radius 形式
    out = run(env.skills.submit_task(
        "terrain.flatten",
        {"region": {"center": [0, 65, 0], "radius": 2}},
        task_id="tf-center",
    ))
    assert "开始做整平" in out
    call = [c for c in env.client.calls if c[0] == "task_run"][-1]
    assert call[3] == {"region": "custom_region_1"}
    assert call[4]["regions"][0]["min"] == {"x": -2.0, "y": 63.0, "z": -2.0}
    assert call[4]["regions"][0]["max"] == {"x": 2.0, "y": 67.0, "z": 2.0}
    env.skills.stop("tf-center")

    # 坐标地点：move.to 生成 custom_place_1 并改写参数
    out = run(env.skills.submit_task(
        "move.to",
        {"place": {"x": 1, "y": 64, "z": 2, "range": 3}},
        task_id="mv-coord",
    ))
    assert "开始做走过去" in out
    call = [c for c in env.client.calls if c[0] == "task_run"][-1]
    assert call[3] == {"place": "custom_place_1"}
    assert call[4] == {"places": [{"id": "custom_place_1", "x": 1.0, "y": 64.0, "z": 2.0, "range": 3}]}
    env.skills.stop("mv-coord")

    # 坐标型 build.structure anchor：改写为自定义地点 id，并核对在区域内
    out = run(env.skills.submit_task(
        "build.structure",
        {"region": "home_yard", "anchor": {"x": 1, "y": 64, "z": 1, "range": 1},
         "shape": "wall", "width": 3, "height": 2, "length": 1},
        task_id="bs-coord",
    ))
    assert "开始做建造" in out
    call = [c for c in env.client.calls if c[0] == "task_run"][-1]
    assert call[3]["anchor"] == "custom_place_1" and call[3]["region"] == "home_yard"
    assert call[4]["places"][0]["id"] == "custom_place_1"
    env.skills.stop("bs-coord")

    # 锚点坐标必须在给定区域内
    out = run(env.skills.submit_task(
        "build.structure",
        {"region": "yard", "anchor": {"x": 3, "y": 64, "z": 4}, "shape": "wall", "width": 3, "height": 2, "length": 1},
        task_id="bs-coord-out",
    ))
    assert "不在区域 yard 内" in out
    assert env.mgr.get("bs-coord-out") is None


def test_coordinate_scope_rejects_outside_whitelist_and_invalid_specs(env):
    before = len(env.mgr.list_tasks())
    out = run(env.skills.submit_task(
        "terrain.flatten", {"region": {"min": [5, 63, 5], "max": [9, 67, 9]}}, task_id="tf-out"
    ))
    assert "不在任何已登记授权区域内" in out and "白名单模式" in out
    out = run(env.skills.submit_task(
        "terrain.flatten", {"region": {"min": [0, 63, 0], "max": [9, 67, 9]}}, task_id="tf-straddle"
    ))
    assert "不在任何已登记授权区域内" in out
    out = run(env.skills.submit_task("move.to", {"place": [10, 64, 10]}, task_id="mv-out"))
    assert "不在任何已登记授权区域内" in out
    out = run(env.skills.submit_task(
        "terrain.flatten", {"region": {"center": [0, 65, 0]}}, task_id="tf-bad-center"
    ))
    assert "没做成" in out
    out = run(env.skills.submit_task("terrain.flatten", {"region": "1,2,3"}, task_id="tf-bad-region"))
    assert "没做成" in out and "x1,y1,z1,x2,y2,z2" in out
    out = run(env.skills.submit_task("move.to", {"place": "1,2,3,999"}, task_id="mv-bad-range"))
    assert "没做成" in out and "1–64" in out
    assert len(env.mgr.list_tasks()) == before


def test_coordinate_scope_fail_closed_when_whitelist_has_no_regions(env):
    env.skills.config = make_cfg(regions=[], places=[], regions_whitelist=True)
    out = run(env.skills.submit_task(
        "terrain.flatten", {"region": {"min": [0, 63, 0], "max": [4, 67, 4]}}, task_id="tf-empty"
    ))
    assert "不在任何已登记授权区域内" in out and "已登记区域：无" in out
    catalog = run(env.skills.task_catalog())
    assert "没有登记任何授权区域" in catalog


def test_blacklist_mode_treats_registered_regions_as_forbidden(env):
    env.skills.config = make_cfg(regions=TASK_REGIONS, places=TASK_PLACES, regions_whitelist=False)

    # 禁区外坐标允许
    out = run(env.skills.submit_task(
        "terrain.flatten", {"region": {"min": [5, 63, 5], "max": [9, 67, 9]}}, task_id="bl-ok"
    ))
    assert "开始做整平" in out
    call = [c for c in env.client.calls if c[0] == "task_run"][-1]
    assert call[3] == {"region": "custom_region_1"}
    assert call[4]["regions"][0]["id"] == "custom_region_1"
    env.skills.stop("bl-ok")

    before = len(env.mgr.list_tasks())
    out = run(env.skills.submit_task(
        "terrain.flatten", {"region": {"min": [0, 63, 0], "max": [5, 67, 5]}}, task_id="bl-hit"
    ))
    assert "与禁区" in out and "黑名单模式" in out
    out = run(env.skills.submit_task("woodcut.gather", {"region": "home_yard"}, task_id="bl-name"))
    assert "黑名单模式下是禁区" in out
    out = run(env.skills.submit_task("move.to", {"place": [0, 64, 0]}, task_id="bl-place"))
    assert "位于禁区" in out and "黑名单模式" in out
    assert len(env.mgr.list_tasks()) == before


# ---------------------------------------------------------------- 有界等待 / 状态快照 / 进度审计


def test_submit_task_bounded_wait_returns_outcome_without_internal_ids(env):
    env.client.task_status_result = {
        "runs": [{
            "run_id": "w1", "task": "woodcut.gather", "state": "finished",
            "result_status": "succeeded", "result_data": {},
        }],
        "active": None,
        "suspended": [],
    }
    out = run(env.skills.submit_task("woodcut.gather", {"region": "yard"}, task_id="w1"))
    assert out == "砍树做完了"
    assert env.mgr.get("w1")["status"] == "completed"


def test_submit_task_bounded_wait_reports_blocked_no_tool(env):
    env.client.task_status_result = {
        "runs": [{
            "run_id": "w2", "task": "mine.collect", "state": "finished",
            "result_status": "blocked", "result_reason": "no_tool",
            "result_data": {"required": "pickaxe"},
        }],
        "active": None,
        "suspended": [],
    }
    out = run(env.skills.submit_task("mine.collect", {"region": "yard"}, task_id="w2"))
    assert out == "采集停下了：需要镐子"
    assert "w2" not in out and "no_tool" not in out and "mine.collect" not in out
    row = env.mgr.get("w2")
    assert row["status"] == "paused" and row["run_status"] == "blocked"


def test_submit_task_bounded_wait_returns_progress_when_still_running(env):
    env.skills.task_wait_seconds = 0.05
    env.skills.task_wait_poll_interval = 0.01
    env.client.task_status_result = {
        "runs": [{
            "run_id": "w3", "task": "mine.collect", "state": "running",
            "progress": {"mined": 1, "target": 6},
        }],
        "active": "w3",
        "suspended": [],
    }
    out = run(env.skills.submit_task("mine.collect", {"region": "yard"}, task_id="w3"))
    assert out == "我正在做采集，目前挖了 1/6 块。做完或卡住我会告诉你。"
    assert "w3" not in out and "mine.collect" not in out and "running" not in out
    assert env.mgr.get("w3")["status"] == "running"


def test_poll_task_runs_audits_progress_only_when_changed(env):
    run(env.skills.submit_task("mine.collect", {"region": "yard"}, task_id="p1"))
    env.client.task_status_result = {
        "runs": [{
            "run_id": "p1", "task": "mine.collect", "state": "running",
            "progress": {"mined": 1, "target": 4},
        }],
        "active": "p1",
        "suspended": [],
    }
    run(env.skills.poll_task_runs())
    run(env.skills.poll_task_runs())
    records = [r for r in env.audit.records if r["kind"] == "character.task.progress"]
    assert len(records) == 1
    assert records[0]["progress"] == {"mined": 1, "target": 4}

    env.client.task_status_result["runs"][0]["progress"] = {"mined": 2, "target": 4}
    run(env.skills.poll_task_runs())
    records = [r for r in env.audit.records if r["kind"] == "character.task.progress"]
    assert len(records) == 2 and records[-1]["progress"]["mined"] == 2


def test_body_state_text_reports_position_stats_held_and_idle(env):
    env.client._status = connected_status(x=1.0, y=64.0, z=2.0, self={
        "x": 1.0, "y": 64.0, "z": 2.0, "health": 17, "food": 14,
        "held": {"name": "iron_pickaxe", "count": 1},
    })
    out = run(env.skills.body_state_text())
    assert "位置 (1.0, 64.0, 2.0)" in out
    assert "生命 17" in out and "饥饿 14" in out
    assert "主手拿着 iron_pickaxe" in out
    assert "你现在没在做事" in out

    env.client._status = connected_status(self={
        "x": 0.0, "y": 64.0, "z": 0.0, "health": 20, "food": 20, "held": None,
    })
    assert "空手" in run(env.skills.body_state_text())


def test_body_state_text_shows_active_task_progress_and_blocked_reason(env):
    run(env.skills.submit_task("terrain.flatten", {"region": "yard"}, task_id="bs1"))
    env.client.task_status_result = {
        "runs": [{
            "run_id": "bs1", "task": "terrain.flatten", "state": "running",
            "progress": {"cut": 3, "filled": 2},
        }],
        "active": "bs1",
        "suspended": [],
    }
    out = run(env.skills.body_state_text())
    assert "你正在做的事：整平（进行中），目前挖了 3 格、填了 2 格" in out
    assert "bs1" not in out and "terrain.flatten" not in out

    env.client.task_status_result = {
        "runs": [{
            "run_id": "bs1", "task": "terrain.flatten", "state": "finished",
            "result_status": "blocked", "result_reason": "no_tool",
            "result_data": {"required": "pickaxe"},
        }],
        "active": None,
        "suspended": [],
    }
    out = run(env.skills.body_state_text())
    assert "你正在做的事：整平（停下了：需要镐子）" in out


def test_body_state_text_offline_and_dead(env):
    env.client._status = {"state": "disconnected", "connected": False, "self": None}
    out = run(env.skills.body_state_text())
    assert "已断线" in out

    env.client._status = connected_status(dead=True, self={
        "x": 0.0, "y": 64.0, "z": 0.0, "health": 0, "food": 20, "held": None,
    })
    out = run(env.skills.body_state_text())
    assert "已经死亡、还没复活" in out
    assert "空手" not in out


def test_build_design_catalog_lists_blueprints_and_anchor_scope(env):
    env.client.task_catalog_result = {
        "tasks": [
            {"name": "build.design", "title": "按蓝图建造", "params": {"region": "region_id", "kind": "enum:template|village|plan"}},
        ],
        "blueprints": {"templates": ["castle", "greenhouse"], "villages": ["cottage"], "plans": ["hut"]},
    }
    text = run(env.skills.task_catalog())
    assert "可建造蓝图" in text and "castle" in text and "cottage" in text and "hut" in text
    assert "build.design" in text

    out = run(env.skills.submit_task(
        "build.design",
        {"region": "home_yard", "kind": "village", "village": "watchtower", "anchor": "station"},
        task_id="bd1",
        requester="u1",
    ))
    assert "按图建造" in out
    call = [c for c in env.client.calls if c[0] == "task_run"][-1]
    assert call[2] == "build.design"
    assert call[4] == {"regions": HOME_YARD_SCOPE["regions"], "places": [STATION_SCOPE]}
    assert env.skills.stop("bd1") == "已叫停。"
