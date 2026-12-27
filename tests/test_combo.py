"""组合模板、自动补做、计划自动推进与通知抑制的定向测试。"""

import asyncio
import json
from types import SimpleNamespace

from mcagent.combo import (
    classify_failure,
    expand_template,
    plan_repair,
    templates_text,
    validate_template_params,
)
from mcagent.goals import GoalManager, validate_plan
from mcagent.notifications import TaskNotifier
from mcagent.skills import CharacterSkills
from mcagent.snapshot import collect_snapshot
from mcagent.state import StateStore
from mcagent.tasks import TaskManager


class FakeAudit:
    def __init__(self):
        self.records = []

    def write(self, record):
        self.records.append(record)


CATALOG = [
    {"name": "woodcut.gather", "title": "伐木",
     "params": {"region": "region_id", "species": "block_id?", "count": "int>=1?"}},
    {"name": "craft.item", "title": "合成",
     "params": {"item": "item_id", "count": "int>=1?", "region": "region_id?"}},
    {"name": "place.station", "title": "放置功能方块",
     "params": {"region": "region_id", "station": "enum:crafting_table|furnace"}},
    {"name": "mine.collect", "title": "采矿",
     "params": {"region": "region_id", "block": "block_id", "count": "int>=1?"}},
    {"name": "smelt.item", "title": "熔炼",
     "params": {"region": "region_id", "item": "item_id", "count": "int>=1?", "fuel": "item_id?"}},
    {"name": "build.structure", "title": "建造",
     "params": {"region": "region_id", "shape": "enum:room|wall|tower|pyramid",
                "width": "int>=1", "height": "int>=1", "length": "int>=1",
                "material": "enum:planks|oak_planks?", "anchor": "id?"}},
    {"name": "ensure.item", "title": "备料",
     "params": {"item": "item_id", "count": "int>=1?", "region": "region_id?"}},
    {"name": "move.to", "title": "走过去", "params": {"place": "place_id"}},
]


class FakeClient:
    def __init__(self):
        self.status_data = {
            "state": "connected",
            "connected": True,
            "username": "mono",
            "self": {"x": 0.0, "y": 64.0, "z": 0.0, "health": 20, "food": 20},
        }
        self.calls = []
        self.task_status_result = {"runs": [], "active": None, "suspended": [], "lease": None}
        self.catalog = {"tasks": CATALOG}
        self.task_run_exc = None

    async def status(self):
        return self.status_data

    async def task_catalog(self):
        return self.catalog

    async def task_run(self, *, run_id, task, params=None, scope=None, priority=None):
        self.calls.append(("task_run", run_id, task, params))
        if self.task_run_exc is not None:
            raise self.task_run_exc
        return {"ok": True, "accepted": True, "run_id": run_id, "status": "running"}

    async def task_status(self):
        self.calls.append(("task_status",))
        return self.task_status_result

    async def task_cancel(self, run_id, reason="cancelled"):
        self.calls.append(("task_cancel", run_id, reason))
        return {"ok": True, "cancelled": True}


def make_cfg():
    pc = SimpleNamespace(
        max_move_distance=256.0,
        nav_timeout_seconds=65.0,
        timeout_seconds=5.0,
        follow_interval_seconds=2.0,
        follow_distance=3.0,
        follow_timeout_seconds=120.0,
        interact_targets=(),
        places=(),
        regions=[
            {"name": "yard", "min": {"x": -4.0, "y": 63.0, "z": -4.0},
             "max": {"x": 4.0, "y": 67.0, "z": 4.0}},
        ],
        regions_whitelist=True,
    )
    return SimpleNamespace(
        player_client=pc,
        limits=SimpleNamespace(chat_max_length=256),
        owner_name="owner",
        admins=[],
        autonomy=SimpleNamespace(speak_qq=False),
    )


def make_env(tmp_path, clock=lambda: 1000.0):
    state = StateStore(tmp_path / "mono-a.sqlite3")
    tasks = TaskManager(state, clock=clock)
    audit = FakeAudit()
    goals = GoalManager(tmp_path / "goals.json", clock=clock, audit=audit)
    client = FakeClient()
    skills = CharacterSkills(client, tasks, config=make_cfg(), audit=audit, goals=goals)
    return SimpleNamespace(
        state=state, tasks=tasks, goals=goals, client=client, skills=skills, audit=audit,
    )


def run(coro):
    return asyncio.run(coro)


def finish_run(task_id, task_name, result_status, *, reason=None, data=None):
    return {
        "runs": [{
            "run_id": task_id,
            "task": task_name,
            "state": "finished",
            "result_status": result_status,
            "result_reason": reason,
            "result_data": data,
        }],
        "active": None,
        "suspended": [],
        "lease": None,
    }


def make_goal(env, steps, *, auto_advance=True, description="组合目标", requester="Alex"):
    return env.goals.create_goal(
        description=description,
        source="user",
        steps=steps,
        requester=requester,
        origin_kind="qq",
        origin_ref="ops-1:FriendMessage:u1",
        auto_advance=auto_advance,
    ).goal


def current_task_id(env, goal_id):
    goal = env.goals.get(goal_id)
    step = goal["steps"][goal["current_step"]]
    return step["task_id"], step["task"]


# ------------------------------------------------------------------ 模板


def test_template_params_and_registration_validation():
    assert "未定义模板" in validate_template_params("nope", {"region": "yard"})[1]
    assert "region" in validate_template_params("iron_pickaxe", {})[1]
    assert "fuel" in validate_template_params("iron_pickaxe", {"region": "yard", "fuel": "bad fuel"})[1]
    assert "不支持参数" in validate_template_params("iron_pickaxe", {"region": "yard", "x": 1})[1]
    assert "width" in validate_template_params("cabin", {"region": "yard", "width": 0})[1]
    assert "整数" in validate_template_params("cabin", {"region": "yard", "width": "5"})[1]
    assert "height" in validate_template_params("cabin", {"region": "yard", "height": 99})[1]
    assert "material" in validate_template_params("cabin", {"region": "yard", "material": "stone"})[1]
    ok, err = validate_template_params(
        "cabin", {"region": "yard", "width": 4, "height": 2, "length": 6, "material": "oak"}
    )
    assert err == "" and ok["material"] == "oak_planks"

    catalog_missing = [t for t in CATALOG if t["name"] != "place.station"]
    steps, _, err = expand_template("iron_pickaxe", {"region": "yard"}, catalog_missing)
    assert steps is None and "place.station" in err and "未注册" in err


def test_iron_pickaxe_and_cabin_expand_to_documented_steps():
    steps, desc, err = expand_template("iron_pickaxe", {"region": "yard"}, CATALOG)
    assert err == "" and len(steps) == 14
    assert [s["title"] for s in steps] == [
        "砍树备原木", "合木板", "合工作台", "放下工作台", "合木棍", "合木镐",
        "采石", "合石镐", "采铁矿", "采煤", "合熔炉", "放下熔炉", "烧铁", "合铁镐",
    ]
    assert [s["task"] for s in steps] == [
        "woodcut.gather", "craft.item", "craft.item", "place.station", "craft.item",
        "craft.item", "mine.collect", "craft.item", "mine.collect", "mine.collect",
        "craft.item", "place.station", "smelt.item", "craft.item",
    ]
    assert steps[12]["params"]["fuel"] == "coal"
    assert steps[1]["params"]["count"] == 3
    assert steps[4]["params"]["count"] == 1
    assert "铁镐" in desc
    steps, _, err = expand_template("iron_pickaxe", {"region": "yard", "fuel": "charcoal"}, CATALOG)
    assert err == "" and steps[12]["params"]["fuel"] == "charcoal"

    steps, desc, err = expand_template("cabin", {"region": "yard"}, CATALOG)
    assert err == "" and len(steps) == 3
    assert [s["task"] for s in steps] == ["woodcut.gather", "craft.item", "build.structure"]
    assert steps[0]["params"]["count"] >= 1
    assert steps[1]["params"]["item"] == "planks"
    assert steps[1]["params"]["count"] == steps[0]["params"]["count"]
    assert steps[2]["params"] == {
        "region": "yard", "shape": "room", "width": 5, "height": 3, "length": 5, "material": "planks",
    }
    assert "估算" in desc and "估算" in steps[0]["title"]

    steps, _, err = expand_template(
        "cabin", {"region": "yard", "width": 4, "height": 2, "length": 4, "material": "oak_planks"}, CATALOG
    )
    assert err == "" and steps[1]["params"]["item"] == "oak_planks"
    assert steps[2]["params"]["material"] == "oak_planks"
    assert steps[2]["params"]["width"] == 4

    text = templates_text()
    assert "iron_pickaxe" in text and "cabin" in text and "14" not in text
    assert "可用组合模板" in text and "估算" in text


def test_task_template_rejects_invalid_without_goal_and_catalog_lists_templates(tmp_path):
    env = make_env(tmp_path)
    catalog_text = run(env.skills.task_catalog())
    assert "可用组合模板" in catalog_text
    assert "iron_pickaxe" in catalog_text and "cabin" in catalog_text
    assert "默认 5" in catalog_text

    bad = run(env.skills.task_template("nope", {"region": "yard"}))
    assert "拒绝" in bad and "未定义模板" in bad
    bad = run(env.skills.task_template("iron_pickaxe", {}))
    assert "拒绝" in bad and "region" in bad
    bad = run(env.skills.task_template("iron_pickaxe", {"region": "unknown_area"}))
    assert "拒绝" in bad
    assert env.goals.list_goals() == [], "非法模板不创建目标"
    assert not [c for c in env.client.calls if c[0] == "task_run"]

    env.client.catalog = {"tasks": [t for t in CATALOG if t["name"] != "smelt.item"]}
    bad = run(env.skills.task_template("iron_pickaxe", {"region": "yard"}))
    assert "拒绝" in bad and "smelt.item" in bad
    assert env.goals.list_goals() == []

    env.client.catalog = {"tasks": CATALOG}
    out = run(env.skills.task_template(
        "iron_pickaxe", {"region": "yard"}, requester="Alex",
        origin_kind="qq", origin_ref="ops-1:FriendMessage:u1",
    ))
    assert "已启动组合模板" in out and "共 14 步" in out
    goal = env.goals.active_goal("user")
    assert goal["template"] == "iron_pickaxe" and goal["auto_advance"] is True
    assert len(goal["steps"]) == 14
    assert goal["steps"][0]["status"] == "running"
    runs = [c for c in env.client.calls if c[0] == "task_run"]
    assert len(runs) == 1 and runs[0][2] == "woodcut.gather"
    assert runs[0][3] == {"region": "yard", "count": 4}
    assert goal["origin_kind"] == "qq" and goal["origin_ref"] == "ops-1:FriendMessage:u1"
    env.state.close()


# ------------------------------------------------------------------ 自动补做规则


def test_plan_repair_rules_for_material_tool_station_and_limits():
    step = {"task": "mine.collect", "params": {"region": "yard", "block": "stone", "count": 3}}
    steps, note, err = plan_repair("tool", "no_tool", {"required": "pickaxe"}, step, region="yard")
    assert err == "" and steps[0]["task"] == "craft.item"
    assert steps[0]["params"]["item"] == "wooden_pickaxe" and "镐" in steps[0]["title"]
    steps, _, err = plan_repair(
        "tool", "no_tool", {"required": "pickaxe"},
        {"task": "mine.collect", "params": {"region": "yard", "block": "iron_ore"}}, region="yard",
    )
    assert err == "" and steps[0]["params"]["item"] == "stone_pickaxe"
    steps, _, err = plan_repair(
        "tool", "no_tool", {"required": "pickaxe"},
        {"task": "mine.collect", "params": {"region": "yard", "block": "diamond_ore"}}, region="yard",
    )
    assert err == "" and steps[0]["params"]["item"] == "iron_pickaxe"
    steps, _, err = plan_repair(
        "tool", "no_tool", {"required": "axe"},
        {"task": "woodcut.gather", "params": {"region": "yard"}}, region="yard",
    )
    assert err == "" and steps[0]["params"]["item"] == "wooden_axe"
    _, _, err = plan_repair("tool", "no_tool", {}, step, region="yard")
    assert "工具类型" in err

    data = {"missing": [
        {"item": "raw_iron", "need": 3, "have": 0},
        {"item": "cobblestone", "need": 8, "have": 2},
        {"item": "oak_log", "need": 2, "have": 0},
    ]}
    steps, _, err = plan_repair("material", "missing_materials", data, step, region="yard")
    assert err == ""
    assert [s["task"] for s in steps] == ["woodcut.gather", "mine.collect", "mine.collect"]
    assert steps[0]["params"]["count"] == 2
    assert {s["params"]["block"] for s in steps[1:]} == {"stone", "iron_ore"}

    steps, _, err = plan_repair(
        "material", "missing_materials",
        {"missing": [{"item": "planks", "shortfall": 4}, {"item": "stick", "shortfall": 2}]},
        {"task": "craft.item", "params": {"item": "wooden_pickaxe", "region": "yard"}}, region="yard",
    )
    assert err == "" and [s["params"]["item"] for s in steps] == ["planks", "stick"]
    assert [s["params"]["count"] for s in steps] == [1, 1]

    _, _, err = plan_repair(
        "material", "missing_materials",
        {"missing": [{"item": "nether_star", "shortfall": 1}]},
        step, region="yard",
    )
    assert "不支持的补做物品" in err
    _, _, err = plan_repair("material", "missing_materials", {}, step, region="yard")
    assert "缺口清单" in err

    steps, _, err = plan_repair(
        "station", "station_required", {"item": "wooden_pickaxe"},
        {"task": "craft.item", "params": {"item": "wooden_pickaxe", "region": "yard"}}, region="yard",
    )
    assert err == "" and [s["task"] for s in steps] == ["craft.item", "place.station"]
    assert steps[0]["params"]["item"] == "crafting_table"
    assert steps[1]["params"]["station"] == "crafting_table"
    steps, _, err = plan_repair(
        "station", "station_not_found", {"region": "yard"},
        {"task": "smelt.item", "params": {"region": "yard", "item": "raw_iron"}}, region="yard",
    )
    assert err == "" and steps[0]["params"]["item"] == "furnace"
    assert steps[1]["params"]["station"] == "furnace"

    many = {"missing": [
        {"item": "planks", "shortfall": 1},
        {"item": "stick", "shortfall": 1},
        {"item": "crafting_table", "shortfall": 1},
        {"item": "furnace", "shortfall": 1},
        {"item": "chest", "shortfall": 1},
    ]}
    _, _, err = plan_repair("material", "missing_materials", many, step, region="yard")
    assert "每轮最多 4 步" in err

    assert classify_failure("timeout", {}, {}) == "transient"
    assert classify_failure("region_not_authorized", {}, {}) == "fatal"
    assert classify_failure("missing_materials", {"missing": [{"item": "coal", "shortfall": 1}]}, {}) == "material"
    assert classify_failure("blocked", {"required": "shovel"}, {}) == "tool"


def test_material_repair_inserts_steps_auto_submits_and_suppresses_notice(tmp_path):
    env = make_env(tmp_path)
    steps, err = validate_plan([
        {"task": "craft.item", "params": {"item": "wooden_pickaxe", "count": 1, "region": "yard"}},
        {"task": "build.structure",
         "params": {"region": "yard", "shape": "room", "width": 5, "height": 3, "length": 5}},
    ], CATALOG)
    assert err == ""
    goal = make_goal(env, steps)
    gid = goal["goal_id"]
    run(env.skills._advance_goal(gid))
    t1, task_name = current_task_id(env, gid)
    assert task_name == "craft.item" and t1

    env.client.task_status_result = finish_run(
        t1, "craft.item", "blocked", reason="missing_materials",
        data={"missing": [{"item": "planks", "shortfall": 4}, {"item": "stick", "shortfall": 2}],
              "material_request": {"items": [{"item": "planks", "shortfall": 4}]}},
    )
    run(env.skills.poll_task_runs())

    goal = env.goals.get(gid)
    assert goal["status"] == "active"
    assert [s["task"] for s in goal["steps"][:3]] == ["craft.item", "craft.item", "craft.item"]
    assert [s["params"]["item"] for s in goal["steps"][:2]] == ["planks", "stick"]
    original = goal["steps"][2]
    assert original["params"]["item"] == "wooden_pickaxe"
    assert original["status"] == "pending" and original["task_id"] == ""
    assert original["attempts"] == 1 and original["repair_rounds"] == 1
    assert original["failures"] == {"material": 1}
    assert goal["current_step"] == 0
    assert goal["steps"][0]["status"] == "running"
    assert goal["repairs"][-1]["action"] == "inserted"
    assert goal["repairs"][-1]["inserted"] == ["补合木板 ×4", "补合木棍 ×4"]
    assert any(r["kind"] == "goal.repair.inserted" for r in env.audit.records)
    assert any(r["kind"] == "task.notify.suppressed" for r in env.audit.records)
    assert env.tasks.get(t1)["notified"] == 1, "补做继续时抑制原步骤通知"
    runs = [c for c in env.client.calls if c[0] == "task_run"]
    assert runs[-1][2] == "craft.item" and runs[-1][3]["item"] == "planks"

    snapshot = run(collect_snapshot(skills=None, tasks=env.tasks, goals=env.goals, activity="", now=1000.0))
    assert "最近补做" in snapshot and "补合木板" in snapshot
    assert "尝试 1 次" in snapshot
    for internal in (gid, "craft.item", "woodcut.gather", "t1"):
        assert internal not in snapshot

    reopened = GoalManager(tmp_path / "goals.json", clock=lambda: 1000.0)
    saved = reopened.get(gid)
    assert saved["repairs"][-1]["action"] == "inserted"
    assert saved["steps"][2]["attempts"] == 1
    assert saved["steps"][2]["repair_rounds"] == 1
    assert saved["steps"][2]["failures"] == {"material": 1}
    assert saved["template"] == "" and saved["auto_advance"] is True
    env.state.close()


def test_station_and_tool_repair_flow_through_goal(tmp_path):
    env = make_env(tmp_path)
    steps, _ = validate_plan([
        {"task": "craft.item", "params": {"item": "wooden_pickaxe", "count": 1, "region": "yard"}},
    ], CATALOG)
    goal = make_goal(env, steps)
    gid = goal["goal_id"]
    run(env.skills._advance_goal(gid))
    t1, _ = current_task_id(env, gid)
    env.client.task_status_result = finish_run(
        t1, "craft.item", "blocked", reason="station_required",
        data={"item": "wooden_pickaxe", "count": 1, "region": "yard"},
    )
    run(env.skills.poll_task_runs())
    goal = env.goals.get(gid)
    assert [s["task"] for s in goal["steps"][:3]] == ["craft.item", "place.station", "craft.item"]
    assert goal["steps"][0]["params"]["item"] == "crafting_table"
    assert goal["steps"][1]["params"]["station"] == "crafting_table"
    assert goal["current_step"] == 0 and goal["steps"][0]["status"] == "running"
    env.state.close()


def test_transient_retry_budget_exhaustion_and_fatal_pause(tmp_path):
    env = make_env(tmp_path)
    steps, _ = validate_plan([
        {"task": "woodcut.gather", "params": {"region": "yard", "count": 2}},
    ], CATALOG)
    goal = make_goal(env, steps)
    gid = goal["goal_id"]
    run(env.skills._advance_goal(gid))
    for attempt in (1, 2):
        tid, name = current_task_id(env, gid)
        env.client.task_status_result = finish_run(tid, name, "blocked", reason="timeout", data={})
        run(env.skills.poll_task_runs())
        goal = env.goals.get(gid)
        assert goal["status"] == "active"
        step = goal["steps"][0]
        assert step["status"] == "running" and step["task_id"] != tid, "瞬态失败自动重试原步骤"
        assert step["attempts"] == attempt + 1
        assert step["failures"] == {"transient": attempt}
        assert goal["repairs"][-1]["action"] == "retry"
        assert env.tasks.get(tid)["notified"] == 1, "重试时抑制旧任务通知"
    tid, name = current_task_id(env, gid)
    env.client.task_status_result = finish_run(tid, name, "blocked", reason="timeout", data={})
    run(env.skills.poll_task_runs())
    goal = env.goals.get(gid)
    assert goal["status"] == "paused"
    assert goal["steps"][0]["status"] == "blocked"
    assert "同类失败已重试 2 次" in goal["reason"]
    assert "已尝试 3 次" in goal["reason"]
    assert goal["repairs"][-1]["action"] == "paused"
    assert env.tasks.get(tid)["notified"] == 0, "目标暂停时保留通知"
    assert any(r["kind"] == "goal.repair.exhausted" for r in env.audit.records)
    env.state.close()

    env2 = make_env(tmp_path / "fatal")
    goal2 = make_goal(env2, steps)
    gid2 = goal2["goal_id"]
    run(env2.skills._advance_goal(gid2))
    tid2, name2 = current_task_id(env2, gid2)
    env2.client.task_status_result = finish_run(
        tid2, name2, "blocked", reason="region_not_authorized", data={"region": "yard"}
    )
    run(env2.skills.poll_task_runs())
    paused = env2.goals.get(gid2)
    assert paused["status"] == "paused" and paused["steps"][0]["status"] == "blocked"
    assert len(paused["steps"]) == 1, "区域未授权不插入补做"
    assert env2.tasks.get(tid2)["notified"] == 0
    env2.state.close()


def test_repair_limits_rounds_and_total_steps(tmp_path):
    env = make_env(tmp_path)
    steps, _ = validate_plan([
        {"task": "craft.item", "params": {"item": "wooden_pickaxe", "count": 1, "region": "yard"}},
    ], CATALOG)
    goal = make_goal(env, steps)
    gid = goal["goal_id"]
    slot = env.goals.check_task_slot("user", "craft.item", {"item": "wooden_pickaxe", "count": 1, "region": "yard"})
    env.goals.bind_task(slot, task_id="t1", task_name="craft.item",
                        params={"item": "wooden_pickaxe", "count": 1, "region": "yard"})
    # 手动模拟已补做 4 轮
    data = json.loads((tmp_path / "goals.json").read_text(encoding="utf-8"))
    data["goals"][0]["steps"][0]["repair_rounds"] = 4
    data["goals"][0]["steps"][0]["status"] = "running"
    (tmp_path / "goals.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    env.goals = GoalManager(tmp_path / "goals.json", clock=lambda: 1000.0, audit=env.audit)
    env.skills.goals = env.goals
    res = env.goals.sync_task_result(
        {"task_id": "t1", "status": "paused", "run_status": "blocked", "reason": "missing_materials"},
        result_data={"missing": [{"item": "planks", "shortfall": 4}]},
    )
    assert res.goal["status"] == "paused"
    assert "每步最多补做 4 轮" in res.goal["reason"]
    env.state.close()

    env2 = make_env(tmp_path / "steps")
    many = [{"task": "craft.item", "params": {"item": "wooden_pickaxe", "count": 1, "region": "yard"}}]
    many += [{"task": "woodcut.gather", "params": {"region": "yard", "count": 1}} for _ in range(18)]
    steps2, err = validate_plan(many, CATALOG)
    assert err == "" and len(steps2) == 19
    goal2 = make_goal(env2, steps2)
    slot2 = env2.goals.check_task_slot("user", "craft.item", {"item": "wooden_pickaxe", "count": 1, "region": "yard"})
    env2.goals.bind_task(slot2, task_id="t1", task_name="craft.item",
                         params={"item": "wooden_pickaxe", "count": 1, "region": "yard"})
    res2 = env2.goals.sync_task_result(
        {"task_id": "t1", "status": "paused", "run_status": "blocked", "reason": "missing_materials"},
        result_data={"missing": [{"item": "planks", "shortfall": 4}, {"item": "stick", "shortfall": 2}]},
    )
    assert res2.goal["status"] == "paused"
    assert "计划总步数超过 20 步" in res2.goal["reason"]
    assert len(res2.goal["steps"]) == 19
    env2.state.close()


# ------------------------------------------------------------------ 自动推进、通知与恢复


def test_plan_advances_automatically_and_only_final_step_notifies(tmp_path):
    env = make_env(tmp_path)
    steps, _ = validate_plan([
        {"task": "woodcut.gather", "params": {"region": "yard", "count": 2}},
        {"task": "craft.item", "params": {"item": "planks", "count": 4, "region": "yard"}},
    ], CATALOG)
    goal = make_goal(env, steps)
    gid = goal["goal_id"]
    run(env.skills._advance_goal(gid))
    t1, _ = current_task_id(env, gid)
    assert env.goals.get(gid)["steps"][0]["status"] == "running"

    env.client.task_status_result = finish_run(t1, "woodcut.gather", "succeeded")
    run(env.skills.poll_task_runs())
    goal = env.goals.get(gid)
    assert goal["status"] == "active" and goal["current_step"] == 1
    assert goal["steps"][0]["status"] == "completed"
    t2 = goal["steps"][1]["task_id"]
    assert t2 and goal["steps"][1]["status"] == "running"
    assert env.tasks.get(t1)["notified"] == 1, "中间步骤抑制通知"
    assert env.tasks.get(t1) not in env.tasks.unnotified_final_tasks()
    assert any(r["kind"] == "task.notify.suppressed" for r in env.audit.records)

    sent = []

    async def send_qq(umo, text):
        sent.append((umo, text))
        return True

    notifier = TaskNotifier(
        env.tasks, config=make_cfg(), skills=env.skills, send_qq=send_qq, audit=env.audit,
        publish_mc=lambda **kwargs: True,
    )
    assert run(notifier.poll_once()) == []
    assert sent == []

    env.client.task_status_result = finish_run(t2, "craft.item", "succeeded")
    run(notifier.poll_once())
    goal = env.goals.get(gid)
    assert goal["status"] == "completed"
    assert env.tasks.get(t2)["notified"] == 1
    assert sent == [("ops-1:FriendMessage:u1", "合成做完了")]
    env.state.close()


def test_resume_paused_goal_continues_original_step_and_old_data_compatible(tmp_path):
    old_goal = {
        "goal_id": "g-0001",
        "description": "旧目标",
        "source": "user",
        "priority": 0,
        "status": "paused",
        "requester": "Alex",
        "origin_kind": "qq",
        "origin_ref": "ops-1:FriendMessage:u1",
        "steps": [{
            "task": "woodcut.gather",
            "title": "砍树",
            "params": {"region": "yard", "count": 1},
            "status": "blocked",
            "task_id": "t1",
            "reason": "region_not_authorized",
            "started_at": 900.0,
            "finished_at": 950.0,
        }],
        "current_step": 0,
        "reason": "步骤卡住：区域未授权",
        "requirements": [],
        "budget": {},
        "deadline": None,
        "created_at": 900.0,
        "updated_at": 950.0,
    }
    (tmp_path / "goals.json").write_text(
        json.dumps({"version": 1, "seq": 1, "goals": [old_goal]}, ensure_ascii=False),
        encoding="utf-8",
    )
    env = make_env(tmp_path)
    loaded = env.goals.get("g-0001")
    assert loaded["template"] == "" and loaded["auto_advance"] is False
    assert loaded["repairs"] == [] and loaded["repair_total"] == 0
    assert loaded["steps"][0]["attempts"] == 0
    assert loaded["steps"][0]["repair_rounds"] == 0
    assert loaded["steps"][0]["failures"] == {}

    out = run(env.skills.task_resume())
    assert "已恢复目标" in out and "继续第 1/1 步" in out
    goal = env.goals.get("g-0001")
    assert goal["status"] == "active" and goal["auto_advance"] is True
    assert goal["steps"][0]["status"] == "running"
    assert goal["steps"][0]["attempts"] == 1
    assert goal["steps"][0]["task_id"] != "t1"
    assert any(r["kind"] == "goal.resumed" for r in env.audit.records)
    assert any(r["kind"] == "goal.step.auto_submitted" for r in env.audit.records)

    assert "不用恢复" in run(env.skills.task_resume())
    env.state.close()
