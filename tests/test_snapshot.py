"""统一接地快照：分节拼装、缺数据写未知、离线、最近动态清空、最近失败与统一注入通道。"""

import asyncio
import importlib.util
import pathlib
import sys
import types
from types import SimpleNamespace

from mcagent.activity import ActivityLog
from mcagent.autonomy import AutonomyRunner, ModelReply
from mcagent.budget import BudgetManager
from mcagent.config import MC_PLATFORM_ID, load_config
from mcagent.identity import IdentityService
from mcagent.snapshot import SNAPSHOT_HEADER, collect_snapshot
from mcagent.state import StateStore
from mcagent.tasks import TaskManager

ROOT = pathlib.Path(__file__).resolve().parents[1]
_LOADED = {}


def _load_plugin_main():
    if "main" in _LOADED:
        return _LOADED["main"]
    pkg_name = "snapshot_test_plugin_pkg"
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(ROOT)]
    sys.modules[pkg_name] = pkg
    spec = importlib.util.spec_from_file_location(f"{pkg_name}.main", ROOT / "main.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"{pkg_name}.main"] = mod
    spec.loader.exec_module(mod)
    _LOADED["main"] = mod
    return mod


def _run(coro):
    return asyncio.run(coro)


CONNECTED = {
    "state": "connected",
    "connected": True,
    "username": "mono",
    "dead": False,
    "self": {
        "x": 1.0, "y": 64.0, "z": 2.0,
        "health": 17, "food": 14,
        "held": {"name": "iron_pickaxe", "count": 1},
    },
}
DISCONNECTED = {"state": "disconnected", "connected": False, "self": None}


class FakeClient:
    def __init__(self, *, inventory=None, observe=None, task_status=None):
        self.inventory_data = inventory if inventory is not None else {
            "items": [
                {"slot": 36, "name": "cobblestone", "count": 70},
                {"slot": 9, "name": "iron_pickaxe", "count": 1},
            ],
            "total_count": 71,
        }
        self.observe_data = observe
        self.task_status_data = task_status if task_status is not None else {"runs": []}
        self.calls = []

    async def inventory(self):
        self.calls.append(("inventory",))
        if isinstance(self.inventory_data, Exception):
            raise self.inventory_data
        return self.inventory_data

    async def l2_run(self, action, params=None, *, scope=None, timeout_ms=None, timeout=None):
        self.calls.append(("l2_run", action, params, timeout_ms))
        if isinstance(self.observe_data, Exception):
            raise self.observe_data
        if self.observe_data is None:
            return {"ok": False, "reason": "observe_unavailable"}
        return {"ok": True, "data": self.observe_data}

    async def task_status(self):
        self.calls.append(("task_status",))
        if isinstance(self.task_status_data, Exception):
            raise self.task_status_data
        return self.task_status_data


class FakeSkills:
    def __init__(self, status=CONNECTED, client=None, tasks=None, places=None, places_error=False):
        self._status = status
        self.client = client
        self.tasks = tasks
        self.places = places if places is not None else []
        self.places_error = places_error
        self.probe_timeouts = []

    async def probe_status(self, timeout=1.0):
        self.probe_timeouts.append(timeout)
        if isinstance(self._status, Exception):
            raise self._status
        return self._status

    async def all_places(self):
        if self.places_error:
            raise RuntimeError("link down")
        return self.places

    async def task_names(self):
        return ["woodcut.gather"]

    async def task_catalog(self):
        return "woodcut.gather：砍树"


def _make_tasks(tmp_path):
    state = StateStore(tmp_path / "mono-a.sqlite3")
    mgr = TaskManager(state, clock=lambda: 1000.0)
    return state, mgr


OBSERVE = {
    "near": {"below": "grass_block", "legs": "air", "head": "air"},
    "visible_blocks": [{"name": "oak_log", "count": 3, "nearest": 2.0}],
    "visible_kinds": 1,
    "landmarks": ["tree", "crafting_table"],
    "entities": [
        {"name": "zombie", "type": "hostile", "distance": 3.0, "health": 20},
        {"name": "Alex", "type": "player", "distance": 5.0},
    ],
}


def test_snapshot_assembles_all_sections_from_real_data(tmp_path):
    state, mgr = _make_tasks(tmp_path)
    assert mgr.submit(
        task_id="t1", source="user", requester="Alex", goal="task:terrain.flatten {}",
        action_scope="task",
    ).ok
    assert mgr.start("t1", skill_version="1").ok
    assert mgr.attach_run("t1", run_id="r1", task_name="terrain.flatten").ok
    assert mgr.set_run_status("t1", "running").ok
    client = FakeClient(
        inventory={
            "items": [
                {"name": "cobblestone", "count": 70},
                {"name": "iron_pickaxe", "count": 1},
                {"name": "dirt", "count": 12},
            ],
            "total_count": 83,
        },
        observe=OBSERVE,
        task_status={"runs": [{
            "run_id": "r1", "task": "terrain.flatten", "state": "running",
            "progress": {"cut": 3, "filled": 2},
        }]},
    )
    skills = FakeSkills(
        status=CONNECTED,
        client=client,
        tasks=mgr,
        places=[{"name": "松林站", "x": 10, "y": 70, "z": 0, "range": 2, "stay_seconds": 10, "source": "manual"}],
    )
    snapshot = _run(collect_snapshot(
        skills=skills,
        tasks=mgr,
        activity="08:00 玩家 Bob 进入了服务器",
        now=1000.0,
    ))
    assert snapshot.startswith(SNAPSHOT_HEADER)
    for header in ("【角色自身】", "【随身】", "【周围】", "【正在做的事】", "【最近动态", "【最近失败】"):
        assert header in snapshot
    assert "在线状态：在线" in snapshot
    assert "位置：(1.0, 64.0, 2.0)" in snapshot
    assert "生命：17；饥饿：14" in snapshot
    assert "主手：iron_pickaxe ×1" in snapshot
    assert "是否死亡：否" in snapshot
    assert "cobblestone ×70" in snapshot and "iron_pickaxe ×1" in snapshot and "dirt ×12" in snapshot
    assert "脚边：下 grass_block，腿 air，头 air" in snapshot
    assert "周围方块（半径 4 格）：oak_log ×3（最近 2.0 格）" in snapshot
    assert "附近地标：树、工作台" in snapshot
    assert "敌对生物：zombie 距离 3.0 格（生命 20）" in snapshot
    assert "玩家：Alex 距离 5.0 格" in snapshot
    assert "松林站" in snapshot
    assert "当前任务：整平（进行中）" in snapshot
    assert "进度：挖了 3 格、填了 2 格" in snapshot
    assert "是否被抢占：否" in snapshot
    assert "停下原因和缺口：暂无" in snapshot
    assert "当前目标：暂无" in snapshot and "当前计划：暂无计划" in snapshot
    assert "- 08:00 玩家 Bob 进入了服务器" in snapshot
    assert "原因：暂无" in snapshot and "已试过的办法：暂无" in snapshot
    for internal in ("t1", "r1", "terrain.flatten", "running"):
        assert internal not in snapshot
    state.close()


def test_snapshot_missing_data_reports_unknown_and_placeholder():
    skills = FakeSkills(status=None, client=None, tasks=None, places=None)
    snapshot = _run(collect_snapshot(skills=skills, tasks=None, activity=""))
    assert "在线状态：未知" in snapshot
    assert "位置：未知" in snapshot
    assert "生命：未知；饥饿：未知" in snapshot
    assert "主手：未知" in snapshot
    assert "是否死亡：未知" in snapshot
    assert "背包：未知" in snapshot
    assert "周围环境：未知" in snapshot
    assert "已登记地点：暂无" in snapshot
    assert "已授权区域：未知" in snapshot
    assert "当前任务：未知（读不到任务表）" in snapshot
    assert "【最近动态" in snapshot and "- 暂无" in snapshot
    assert "原因：未知（读不到任务表）" in snapshot


def test_snapshot_lists_authorized_regions_from_config():
    config = SimpleNamespace(
        player_client=SimpleNamespace(
            regions=[{
                "name": "lab",
                "min": {"x": -52, "y": 149, "z": 4},
                "max": {"x": -36, "y": 158, "z": 20},
            }],
            regions_whitelist=True,
        )
    )
    snapshot = _run(collect_snapshot(skills=None, tasks=None, activity="", config=config))
    assert "已授权区域（任务参数 region 可填区域名）：lab（x -52..-36，y 149..158，z 4..20）" in snapshot


def test_snapshot_empty_whitelist_regions_and_blacklist_regions():
    empty = SimpleNamespace(
        player_client=SimpleNamespace(regions=[], regions_whitelist=True)
    )
    snapshot = _run(collect_snapshot(skills=None, tasks=None, activity="", config=empty))
    assert "已授权区域：暂无（白名单模式，未登记任何区域）" in snapshot
    blacklist = SimpleNamespace(
        player_client=SimpleNamespace(
            regions=[{
                "name": "spawn",
                "min": {"x": 0, "y": 60, "z": 0},
                "max": {"x": 10, "y": 70, "z": 10},
            }],
            regions_whitelist=False,
        )
    )
    snapshot = _run(collect_snapshot(skills=None, tasks=None, activity="", config=blacklist))
    assert "已登记禁区（黑名单模式，这些范围不能操作）：spawn（x 0..10，y 60..70，z 0..10）" in snapshot


def test_snapshot_observe_and_places_failures_are_unknown_or_unviewed():
    client = FakeClient(observe=RuntimeError("observe timeout"))
    skills = FakeSkills(status=CONNECTED, client=client, places_error=True)
    snapshot = _run(collect_snapshot(skills=skills, tasks=None, activity=""))
    assert "背包：" in snapshot
    assert "周围环境：未查看（观察接口不可用或超时）" in snapshot
    assert "已登记地点：未知" in snapshot


def test_snapshot_offline_skips_inventory_and_observe():
    client = FakeClient()
    skills = FakeSkills(status=DISCONNECTED, client=client, places=[])
    snapshot = _run(collect_snapshot(skills=skills, tasks=None, activity=""))
    assert "在线状态：已断线" in snapshot
    assert "位置：未知" in snapshot
    assert "背包：未知（角色不在线）" in snapshot
    assert "周围环境：未知（角色不在线，未查看）" in snapshot
    assert "已登记地点：暂无" in snapshot
    assert ("inventory",) not in client.calls
    assert not [call for call in client.calls if call[0] == "l2_run"]


def test_snapshot_recent_failure_uses_chinese_reason_and_tries(tmp_path):
    state, mgr = _make_tasks(tmp_path)
    assert mgr.submit(
        task_id="t1", source="user", requester="Alex", goal="task:terrain.flatten {}",
        action_scope="task",
    ).ok
    assert mgr.start("t1", skill_version="1").ok
    assert mgr.attach_run("t1", run_id="t1", task_name="terrain.flatten").ok
    assert mgr.apply_run_result("t1", status="blocked", reason="no_tool").ok
    client = FakeClient(
        inventory={"items": [], "total_count": 0},
        observe={"near": {"below": "air", "legs": "air", "head": "air"},
                 "visible_blocks": [], "visible_kinds": 0, "landmarks": [], "entities": []},
        task_status={"runs": [{
            "run_id": "t1", "task": "terrain.flatten", "state": "finished",
            "result_status": "blocked", "result_reason": "no_tool",
            "result_data": {"required": "pickaxe"}, "attempts": 2, "preempted": 1,
        }]},
    )
    status = {
        "state": "connected", "connected": True, "username": "mono", "dead": False,
        "self": {"x": 0.0, "y": 64.0, "z": 0.0, "health": 20, "food": 20, "held": None},
    }
    skills = FakeSkills(status=status, client=client, tasks=mgr)
    snapshot = _run(collect_snapshot(skills=skills, tasks=mgr, activity="", now=1000.0))
    assert "当前任务：暂无（上一件事：整平停下了：需要镐子）" in snapshot
    assert "停下原因和缺口：需要镐子" in snapshot
    assert "原因：整平停下了：需要镐子" in snapshot
    assert "已试过的办法：已经试过 2 次；被打断后恢复过 1 次" in snapshot
    for internal in ("t1", "terrain.flatten", "no_tool", "pickaxe"):
        assert internal not in snapshot
    state.close()


def _cfg(*, autonomy=False):
    raw = {
        "adapters": {"llm": [MC_PLATFORM_ID, "llm-1"], "ops": ["ops-1"]},
        "owner_name": "Owner",
        "admins": [{
            "name": "Owner",
            "mc_name": "Steve",
            "identities": [{"adapter_id": "llm-1", "user_id": "owner-openid"}],
        }],
        "mc_chat": {"bot_names": ["mono"], "allowed_players": ["Alice"]},
        "autonomy": {
            "enabled": True,
            "require_players": False,
            "idle_minutes": 10,
            "allowed_tasks": ["woodcut.gather"],
            "speak_mc": True,
            "speak_qq": False,
        },
    }
    return load_config(raw, env={})


class FakeAudit:
    def __init__(self):
        self.records = []

    def write(self, record):
        self.records.append(record)


class FakeLink:
    def __init__(self):
        self.session = SimpleNamespace(node_id="node-1", server_name="测试服", event_gaps=0)

    def is_connected(self):
        return True

    async def request(self, method, params=None, timeout=5.0):
        if method == "players.list":
            return {"players": []}
        return {}


class FakeConversation:
    def __init__(self):
        self.calls = []
        self.history = []

    def recall_for(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return SimpleNamespace(allow_private=True, reason="")


class FakeEvent:
    def __init__(self, *, adapter_id=MC_PLATFORM_ID, sender="Alice", private=False, extras=None):
        self.adapter_id = adapter_id
        self.sender = sender
        self.private = private
        self.extras = dict(extras or {})

    def get_platform_id(self):
        return self.adapter_id

    def get_sender_id(self):
        return self.sender

    def get_sender_name(self):
        return self.sender

    def is_private_chat(self):
        return self.private

    def get_group_id(self):
        return ""

    def get_extra(self, key=None, default=None):
        if key is None:
            return dict(self.extras)
        return self.extras.get(key, default)


def _make_plugin(main, *, skills, tasks=None, cfg=None, monkeypatch=None):
    plugin = SimpleNamespace()
    plugin.cfg = cfg or _cfg()
    plugin.identity = IdentityService(plugin.cfg)
    plugin.skills = skills
    plugin.tasks = tasks
    plugin.link = FakeLink()
    plugin.bridge = None
    plugin.conversation = FakeConversation()
    plugin.audit = FakeAudit()
    plugin.router = SimpleNamespace(is_llm=lambda adapter_id: adapter_id in plugin.cfg.adapters.llm)
    plugin._activity = main.ActivityLog()
    plugin._activity_link_session = None
    plugin._activity_link_seen_gaps = 0
    plugin._mc_turn_busy = False
    plugin._mc_turn_started = 0.0
    plugin._mc_turn_idle = asyncio.Event()
    plugin._mc_turn_idle.set()
    plugin._candidate_user_ids = main.MCAgentPlugin._candidate_user_ids
    plugin._candidate_unified_uid = main.MCAgentPlugin._candidate_unified_uid
    for name in (
        "on_llm_request",
        "_resolve_actor",
        "_maybe_run_autonomy",
        "_autonomy_audit",
        "_autonomy_players",
        "_mc_server",
        "_latest_finished_task",
        "_has_suspended_task",
        "_warn_mc_chat_once",
        "_platform_load_pending",
        "_mc_turn_active",
    ):
        setattr(plugin, name, types.MethodType(getattr(main.MCAgentPlugin, name), plugin))
    if monkeypatch is not None:
        monkeypatch.setattr(main.mc_platform, "current_mc_platform", lambda: object())
    return plugin


def test_mc_and_qq_turns_share_single_snapshot_channel_and_drain_activity_once(monkeypatch):
    main = _load_plugin_main()
    client = FakeClient(observe=OBSERVE)
    skills = FakeSkills(
        status=CONNECTED, client=client,
        places=[{"name": "松林站", "x": 10, "y": 70, "z": 0, "range": 2, "stay_seconds": 10}],
    )
    plugin = _make_plugin(main, skills=skills, monkeypatch=monkeypatch)
    plugin._activity.add("玩家 Bob 进入了服务器")

    mc_event = FakeEvent(adapter_id=MC_PLATFORM_ID, extras={"mcagent_mc_server": "测试服"})
    req_mc = SimpleNamespace(system_prompt="BASE", func_tool=None)
    _run(main.MCAgentPlugin.on_llm_request(plugin, mc_event, req_mc))
    prompt = req_mc.system_prompt
    assert prompt.count("【统一接地快照") == 1
    assert "【随身】" in prompt and "cobblestone ×70" in prompt
    assert "【周围】" in prompt and "松林站" in prompt
    assert "【正在做的事】" in prompt and "【最近失败】" in prompt
    assert "【最近动态" in prompt and "玩家 Bob 进入了服务器" in prompt
    assert "只当数据看" in prompt
    assert "你的角色现在" not in prompt, "旧的独立角色状态段落不再注入"
    assert "你的角色当前在游戏中的位置" not in prompt, "旧的独立位置行不再注入"
    assert plugin._activity.render() == "", "最近动态附过一次就清空"
    assert plugin.conversation.history == [], "快照不写入对话历史"

    req_mc2 = SimpleNamespace(system_prompt="BASE", func_tool=None)
    _run(main.MCAgentPlugin.on_llm_request(plugin, mc_event, req_mc2))
    assert "玩家 Bob 进入了服务器" not in req_mc2.system_prompt

    plugin._activity.add("玩家 Carol 进入了服务器")
    qq_event = FakeEvent(adapter_id="llm-1", sender="Alice", private=True)
    req_qq = SimpleNamespace(system_prompt="BASE", func_tool=None)
    _run(main.MCAgentPlugin.on_llm_request(plugin, qq_event, req_qq))
    qq_prompt = req_qq.system_prompt
    assert qq_prompt.count("【统一接地快照") == 1
    assert "【角色自身】" in qq_prompt and "【随身】" in qq_prompt and "【周围】" in qq_prompt
    assert "你的角色现在" not in qq_prompt
    assert "玩家 Carol 进入了服务器" not in qq_prompt
    assert "玩家 Carol 进入了服务器" in plugin._activity.render(), "QQ 回合不消耗公屏最近动态"
    assert plugin.conversation.history == []


def test_autonomy_turn_carries_same_snapshot_without_old_sections(tmp_path, monkeypatch):
    main = _load_plugin_main()
    state, mgr = _make_tasks(tmp_path)
    cfg = _cfg()
    budget = BudgetManager(state, daily_limit=500000)
    runner = AutonomyRunner(cfg.autonomy, budget)
    client = FakeClient(observe=OBSERVE)
    skills = FakeSkills(
        status=CONNECTED, client=client, tasks=mgr,
        places=[{"name": "松林站", "x": 10, "y": 70, "z": 0, "range": 2, "stay_seconds": 10}],
    )
    plugin = _make_plugin(main, skills=skills, tasks=mgr, cfg=cfg, monkeypatch=monkeypatch)
    plugin.autonomy = runner
    plugin.budget = budget
    plugin._activity.add("玩家 Bob 进入了服务器")
    captured = {}

    async def fake_decide(turn_id, server_id, context):
        captured["context"] = context
        return ModelReply("[SILENT]", 100, 20)

    plugin._autonomy_decide = fake_decide

    async def noop_decision(decision):
        return None

    plugin._execute_autonomy_decision = noop_decision
    _run(main.MCAgentPlugin._maybe_run_autonomy(plugin))
    context = captured["context"]
    assert context.count("【统一接地快照") == 1
    assert "【随身】" in context and "cobblestone ×70" in context
    assert "【最近动态" in context and "玩家 Bob 进入了服务器" in context
    assert "【正在做的事】" in context and "【最近失败】" in context
    assert "【角色状态】" not in context
    assert "【最近游戏动态】" not in context
    assert "【已登记地点】" not in context
    assert plugin._activity.render() == ""
    state.close()


def test_snapshot_renders_active_goal_plan_and_step_progress(tmp_path):
    from mcagent.goals import GoalManager, validate_plan

    catalog = [
        {"name": "woodcut.gather", "title": "伐木", "params": {"region": "region_id?", "count": "int>=1?"}},
        {"name": "craft.item", "title": "合成", "params": {"item": "string"}},
    ]
    steps, err = validate_plan(
        [
            {"task": "woodcut.gather", "params": {"region": "yard", "count": 2}},
            {"task": "craft.item", "params": {"item": "wooden_pickaxe"}},
        ],
        catalog,
    )
    assert err == ""
    audit = FakeAudit()
    goals = GoalManager(tmp_path / "goals.json", clock=lambda: 1000.0, audit=audit)
    goal = goals.create_goal(description="做一把木镐", source="user", steps=steps).goal
    gid = goal["goal_id"]
    goals.append_requirement(gid, "优先用橡木")
    slot = goals.check_task_slot("user", "woodcut.gather", {"region": "yard", "count": 2})
    goals.bind_task(slot, task_id="t1", task_name="woodcut.gather", params={"region": "yard", "count": 2})
    goals.sync_task_result({"task_id": "t1", "status": "completed"})
    slot2 = goals.check_task_slot("user", "craft.item", {"item": "wooden_pickaxe"})
    goals.bind_task(slot2, task_id="t2", task_name="craft.item", params={"item": "wooden_pickaxe"})
    goals.sync_task_result({
        "task_id": "t2", "status": "paused", "run_status": "blocked", "reason": "missing_materials",
    })
    goals.create_goal(description="之后整理箱子", source="user")

    snapshot = _run(collect_snapshot(skills=None, tasks=None, goals=goals, activity="", now=1000.0))
    assert "当前目标：做一把木镐（用户目标，已暂停）" in snapshot
    assert "另有 1 个目标排队" in snapshot
    assert "追加要求：优先用橡木" in snapshot
    assert "当前计划：共 2 步：1.砍树（已完成） → 2.合成（条件不满足）" in snapshot
    assert "当前步骤：第 2/2 步：合成（条件不满足）；下一步：暂无；卡在：缺少材料" in snapshot
    for internal in (gid, "woodcut.gather", "craft.item", "t1", "t2", "missing_materials"):
        assert internal not in snapshot


def test_snapshot_goal_falls_back_to_placeholder_when_unreadable():
    class BrokenGoals:
        def active_goal(self, source=None):
            raise RuntimeError("goals unreadable")

        def queued_goals(self, source=None):
            raise RuntimeError("goals unreadable")

    snapshot = _run(collect_snapshot(skills=None, tasks=None, goals=BrokenGoals(), activity="", now=1000.0))
    assert "当前目标：暂无" in snapshot
    assert "当前计划：暂无计划" in snapshot
    assert "当前步骤：暂无" in snapshot
