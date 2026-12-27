"""Tests for the autonomy wiring: per-source task slots, hooks, and action execution."""

import asyncio
import importlib.util
import pathlib
import sys
import types
from types import SimpleNamespace

import pytest

from mcagent.autonomy import (
    ACTION_GO_PLACE,
    ACTION_SAY,
    ACTION_SILENT,
    ACTION_TASK,
    AUTONOMOUS_PRIORITY,
    AutonomyDecision,
    AutonomyRunner,
    ModelReply,
)
from mcagent.budget import BudgetManager
from mcagent.config import MC_PLATFORM_ID, load_config
from mcagent.context import build_llm_context
from mcagent.identity import IdentityService
from mcagent.skills import CharacterSkills
from mcagent.state import StateStore
from mcagent.tasks import TaskManager

ROOT = pathlib.Path(__file__).resolve().parents[1]
_LOADED = {}


def _load_plugin_main():
    if "main" in _LOADED:
        return _LOADED["main"]
    pkg_name = "autonomy_wiring_plugin_pkg"
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(ROOT)]
    sys.modules[pkg_name] = pkg
    spec = importlib.util.spec_from_file_location(f"{pkg_name}.main", ROOT / "main.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"{pkg_name}.main"] = mod
    spec.loader.exec_module(mod)
    _LOADED["main"] = mod
    return mod


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ task slots


def make_tasks(tmp_path):
    state = StateStore(tmp_path / "mono-a.sqlite3")
    stop_calls = []
    mgr = TaskManager(state, clock=lambda: 1000.0, stop_hook=stop_calls.append)
    return state, mgr, stop_calls


def submit_task(mgr, tid, source="user"):
    return mgr.submit(task_id=tid, source=source, requester="r", goal=f"task:{tid}", action_scope="task")


def test_user_and_autonomous_root_tasks_coexist_one_per_source(tmp_path):
    state, mgr, _ = make_tasks(tmp_path)
    assert submit_task(mgr, "auto-1", "autonomous").ok
    assert not submit_task(mgr, "auto-2", "autonomous").ok
    assert submit_task(mgr, "user-1", "user").ok
    assert not submit_task(mgr, "user-2", "user").ok
    assert mgr.active_task("user")["task_id"] == "user-1"
    assert mgr.active_task("autonomous")["task_id"] == "auto-1"
    state.close()

    state2, mgr2, _ = make_tasks(tmp_path / "b")
    assert submit_task(mgr2, "user-1", "user").ok
    assert not submit_task(mgr2, "auto-1", "autonomous").ok
    state2.close()


def test_start_rejects_cross_source_conflicts_only(tmp_path):
    state, mgr, _ = make_tasks(tmp_path)
    assert submit_task(mgr, "auto-1", "autonomous").ok
    assert mgr.start("auto-1", skill_version="1").ok
    assert submit_task(mgr, "user-1", "user").ok
    assert mgr.start("user-1", skill_version="1").ok
    state.close()


# ------------------------------------------------------------------ skills glue


def make_skills(tmp_path):
    state = StateStore(tmp_path / "mono-a.sqlite3")
    stop_calls = []
    mgr = TaskManager(state, clock=lambda: 1000.0, stop_hook=stop_calls.append)
    client = FakeClient()
    cfg = SimpleNamespace(
        player_client=SimpleNamespace(
            max_move_distance=256.0,
            nav_timeout_seconds=65.0,
            timeout_seconds=5.0,
            follow_interval_seconds=2.0,
            follow_distance=3.0,
            follow_timeout_seconds=120.0,
            interact_targets=(),
            places=[],
            regions=[],
        ),
        limits=SimpleNamespace(chat_max_length=40),
    )
    skills = CharacterSkills(client, mgr, config=cfg)
    return SimpleNamespace(skills=skills, client=client, tasks=mgr, state=state, stop_calls=stop_calls)


class FakeClient:
    def __init__(self):
        self.status_data = {
            "state": "connected",
            "connected": True,
            "username": "mono",
            "self": {"x": 0.0, "y": 64.0, "z": 0.0, "health": 20, "food": 20},
        }
        self.calls = []
        self.task_runs = []
        self.task_status_result = {"runs": [], "active": None, "suspended": [], "lease": None}
        self.l2_run_result = {
            "ok": True,
            "action": "go_to",
            "status": "succeeded",
            "summary": "已到达",
            "reason": None,
            "at": 1,
            "data": {},
        }
        self.catalog = {"tasks": [{"name": "woodcut.gather", "title": "伐木"}]}

    async def status(self):
        return self.status_data

    async def task_run(self, *, run_id, task, params=None, scope=None, priority=None):
        self.calls.append(("task_run", run_id, task, priority))
        self.task_runs.append(
            {"run_id": run_id, "task": task, "params": params, "scope": scope, "priority": priority}
        )
        return {"ok": True, "accepted": True, "run_id": run_id, "status": "running"}

    async def task_status(self):
        self.calls.append(("task_status",))
        return self.task_status_result

    async def task_cancel(self, run_id, reason="cancelled"):
        self.calls.append(("task_cancel", run_id, reason))
        return {"ok": True, "cancelled": True}

    async def task_catalog(self):
        return self.catalog

    async def l2_actions(self):
        return {
            "actions": [
                {"name": "go_to", "summary": "走", "params": {"x": "number", "y": "number", "z": "number"}},
                {"name": "dig_block", "summary": "挖", "params": {"x": "number", "y": "number", "z": "number"}},
            ]
        }

    async def l2_run(self, action, params=None, *, scope=None, timeout_ms=None, timeout=None):
        self.calls.append(("l2_run", action, params))
        return self.l2_run_result


def test_submit_task_autonomous_passes_source_and_priority(tmp_path):
    env = make_skills(tmp_path)
    text = run(
        env.skills.submit_task(
            "woodcut.gather",
            {},
            requester="autonomy",
            origin_kind="autonomous",
            source="autonomous",
            priority=AUTONOMOUS_PRIORITY,
        )
    )
    assert "开始做" in text and "已提交" not in text
    assert env.client.task_runs[0]["priority"] == AUTONOMOUS_PRIORITY
    tasks = env.tasks.list_tasks()
    assert len(tasks) == 1 and tasks[0]["source"] == "autonomous"
    assert tasks[0]["origin_kind"] == "autonomous"
    env.state.close()


def test_user_task_submission_allowed_while_autonomous_task_runs(tmp_path):
    env = make_skills(tmp_path)
    assert "开始做" in run(
        env.skills.submit_task("woodcut.gather", {}, source="autonomous", priority=100, origin_kind="autonomous")
    )
    assert "开始做" in run(env.skills.submit_task("woodcut.gather", {}, requester="Alex"))
    runs = env.client.task_runs
    assert len(runs) == 2
    assert runs[0]["priority"] == 100
    assert runs[1]["priority"] is None
    sources = {t["source"] for t in env.tasks.list_tasks()}
    assert sources == {"autonomous", "user"}
    env.state.close()


def test_stop_without_id_prefers_user_task_then_autonomous(tmp_path):
    env = make_skills(tmp_path)
    run(env.skills.submit_task("woodcut.gather", {}, task_id="auto-1", source="autonomous", priority=100))
    run(env.skills.submit_task("woodcut.gather", {}, task_id="user-1"))
    assert env.skills.stop() == "已叫停。"
    assert env.tasks.get("user-1")["status"] == "stopped"
    assert env.tasks.get("auto-1")["status"] == "running"
    assert env.skills.stop() == "已叫停。"
    assert env.tasks.get("auto-1")["status"] == "stopped"
    env.state.close()


def test_run_do_cancels_autonomous_task_before_l2_action(tmp_path):
    env = make_skills(tmp_path)
    run(env.skills.submit_task("woodcut.gather", {}, task_id="auto-1", source="autonomous", priority=100))
    result = run(env.skills.run_do("go_to", {"x": 1, "y": 64, "z": 1}, requester="Alex"))
    assert "已到达" in result and "go_to 成功" not in result
    assert env.tasks.get("auto-1")["status"] == "stopped"
    assert env.stop_calls == ["auto-1"]
    assert any(c[0] == "l2_run" and c[1] == "go_to" for c in env.client.calls)
    env.state.close()


def test_suspended_autonomous_task_pauses_and_resumes_on_sync(tmp_path):
    env = make_skills(tmp_path)
    run(env.skills.submit_task("woodcut.gather", {}, task_id="auto-1", source="autonomous", priority=100))
    tid = "auto-1"
    env.client.task_status_result = {
        "runs": [{"run_id": tid, "task": "woodcut.gather", "state": "suspended", "result_status": None}],
        "suspended": [{"run_id": tid, "task": "woodcut.gather", "state": "suspended"}],
        "active": None,
        "lease": None,
    }
    run(env.skills.poll_task_runs())
    row = env.tasks.get(tid)
    assert row["status"] == "paused"
    assert row["run_status"] == "suspended"

    env.client.task_status_result = {
        "runs": [{"run_id": tid, "task": "woodcut.gather", "state": "running", "result_status": None}],
        "suspended": [],
        "active": {"run_id": tid, "task": "woodcut.gather"},
        "lease": {"run_id": tid},
    }
    run(env.skills.poll_task_runs())
    row = env.tasks.get(tid)
    assert row["status"] == "running"
    assert row["run_status"] == "running"
    env.state.close()


# ------------------------------------------------------------------ main hooks


def _cfg(**overrides):
    raw = {
        "adapters": {"llm": [MC_PLATFORM_ID, "llm-1"], "ops": ["ops-1"]},
        "owner_name": "Owner",
        "admins": [
            {
                "name": "Owner",
                "mc_name": "Steve",
                "identities": [
                    {"adapter_id": "llm-1", "user_id": "llm-openid-owner"},
                    {"adapter_id": "ops-1", "user_id": "ops-openid-owner"},
                ],
            }
        ],
        "autonomy": {
            "enabled": True,
            "require_players": True,
            "idle_minutes": 10,
            "allowed_tasks": ["woodcut.gather"],
            "speak_mc": True,
            "speak_qq": False,
        },
    }
    raw.update(overrides)
    return load_config(raw, env={})


class FakeAudit:
    def __init__(self):
        self.records = []

    def write(self, record):
        self.records.append(record)


class FakeToolSet:
    def __init__(self):
        self.removed = []

    def remove_tool(self, name):
        self.removed.append(name)


class FakeEvent:
    def __init__(self, *, autonomy_turn="", source="", source_id="", server=""):
        self._autonomy_turn = autonomy_turn
        self.source = source
        self.source_id = source_id
        self._server = server

    def get_platform_id(self):
        return MC_PLATFORM_ID

    def get_sender_id(self):
        return "survival"

    def get_sender_name(self):
        return "Scheduler"

    def is_private_chat(self):
        return False

    def get_group_id(self):
        return "survival"

    def get_extra(self, key=None, default=None):
        if key == "mcagent_autonomy":
            return self._autonomy_turn or default
        if key == "mcagent_mc_server":
            return self._server or default
        if key is None:
            return {}
        return default

    def clear_result(self):
        self.cleared = True


def make_plugin(main, *, cfg=None, skills=None, tasks=None, autonomy=None, link=None):
    plugin = SimpleNamespace()
    plugin.cfg = cfg or _cfg()
    plugin.identity = IdentityService(plugin.cfg)
    plugin.skills = skills
    plugin.tasks = tasks
    plugin.autonomy = autonomy
    plugin.budget = None
    plugin.link = link
    plugin.conversation = None
    plugin.audit = FakeAudit()
    plugin.router = SimpleNamespace(is_llm=lambda adapter_id: adapter_id in plugin.cfg.adapters.llm)
    plugin._mc_chat_warned = set()
    plugin._autonomy_waiters = {}
    plugin._autonomy_lock = asyncio.Lock()
    plugin._mc_turn_busy = False
    plugin._mc_turn_started = 0.0
    plugin._mc_turn_idle = asyncio.Event()
    plugin._mc_turn_idle.set()
    plugin._mc_turn_release_task = None
    plugin._tasks = set()
    plugin.sent_qq = []
    for name in (
        "_resolve_actor",
        "_warn_mc_chat_once",
        "_mc_turn_active",
        "_cancel_mc_turn_release",
        "_begin_mc_turn",
        "_end_mc_turn",
        "_schedule_mc_turn_release",
        "_spawn",
        "on_llm_request",
        "on_llm_response",
        "on_autonomy_result",
        "on_turn_decorated",
        "on_agent_done",
        "_maybe_run_autonomy",
        "_execute_autonomy_decision",
        "_autonomy_say",
        "_autonomy_audit",
        "_owner_umo",
        "_mc_server",
        "_latest_finished_task",
        "_has_suspended_task",
        "_autonomy_players",
        "_autonomy_decide",
        "_queue_autonomy_turn",
    ):
        setattr(plugin, name, types.MethodType(getattr(main.MCAgentPlugin, name), plugin))
    plugin._autonomy_turn_id = lambda event: main.MCAgentPlugin._autonomy_turn_id(event)
    return plugin


def test_autonomy_turn_id_detects_legacy_extra_and_wakeup_source_id():
    main = _load_plugin_main()
    assert main.MCAgentPlugin._autonomy_turn_id(FakeEvent(autonomy_turn="t-1")) == "t-1"
    event = SimpleNamespace(
        source="plugin",
        source_id=f"{main.AUTONOMY_SOURCE_PREFIX}t-2",
        get_extra=lambda key=None, default=None: default,
    )
    assert main.MCAgentPlugin._autonomy_turn_id(event) == "t-2"
    other = SimpleNamespace(source="cron", source_id="x", get_extra=lambda key=None, default=None: default)
    assert main.MCAgentPlugin._autonomy_turn_id(other) == ""


def test_on_llm_request_strips_tools_and_injects_autonomy_context():
    main = _load_plugin_main()
    plugin = make_plugin(main, skills=object())
    event = FakeEvent(autonomy_turn="t-1")
    tools = FakeToolSet()
    req = SimpleNamespace(system_prompt="BASE", func_tool=tools)
    run(main.MCAgentPlugin.on_llm_request(plugin, event, req))
    assert "自主活动回合" in req.system_prompt
    assert "玩家在游戏公屏里点名你说话" not in req.system_prompt
    assert set(tools.removed) == set(main._ALL_TOOL_NAMES)


def test_on_decorating_result_clears_only_autonomy_events():
    main = _load_plugin_main()
    plugin = make_plugin(main)
    auto = FakeEvent(autonomy_turn="t-1")
    auto.cleared = False
    run(main.MCAgentPlugin.on_autonomy_result(plugin, auto))
    assert auto.cleared is True
    normal = FakeEvent()
    normal.cleared = False
    run(main.MCAgentPlugin.on_autonomy_result(plugin, normal))
    assert normal.cleared is False


def test_on_llm_response_resolves_waiter_with_text_and_usage():
    main = _load_plugin_main()
    plugin = make_plugin(main)

    async def scenario():
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        plugin._autonomy_waiters["t-1"] = future
        event = FakeEvent(autonomy_turn="t-1")
        tool_resp = SimpleNamespace(
            completion_text="", tools_call_name=["mc_do"], usage=None
        )
        await main.MCAgentPlugin.on_llm_response(plugin, event, tool_resp)
        assert not future.done()
        resp = SimpleNamespace(
            completion_text="SAY 你好",
            tools_call_name=[],
            usage=SimpleNamespace(input_other=10, input_cached=2, output=5),
        )
        await main.MCAgentPlugin.on_llm_response(plugin, event, resp)
        return future.result()

    reply = run(scenario())
    assert reply.text == "SAY 你好"
    assert reply.input_tokens == 12 and reply.output_tokens == 5


def test_queue_autonomy_turn_publishes_cron_event_with_marker():
    main = _load_plugin_main()
    plugin = make_plugin(main)
    queue = asyncio.Queue()
    plugin.context = SimpleNamespace(get_event_queue=lambda: queue)

    run(main.MCAgentPlugin._queue_autonomy_turn(plugin, "t-1", "PROMPT", "node-1"))
    assert queue.qsize() == 1
    event = queue.get_nowait()
    assert event.message_str == "PROMPT"
    assert event.get_extra("mcagent_autonomy") == "t-1"
    assert event.unified_msg_origin == f"{MC_PLATFORM_ID}:GroupMessage:node-1"


def test_queue_autonomy_turn_drops_when_event_queue_full():
    main = _load_plugin_main()
    plugin = make_plugin(main)
    plugin.cfg.limits.event_queue_max = 10
    queue = asyncio.Queue()
    for i in range(10):
        queue.put_nowait(i)
    plugin.context = SimpleNamespace(get_event_queue=lambda: queue)

    run(main.MCAgentPlugin._queue_autonomy_turn(plugin, "t-1", "PROMPT", "node-1"))
    assert queue.qsize() == 10


def test_autonomy_decide_waits_for_matching_response():
    main = _load_plugin_main()
    plugin = make_plugin(main)

    async def fake_queue(turn_id, prompt, server_id):
        assert turn_id == "t-1" and prompt == "PROMPT" and server_id == "node-1"
        assert plugin._mc_turn_busy is True
        plugin._autonomy_waiters[turn_id].set_result(ModelReply("SAY hi", 3, 4))

    plugin._queue_autonomy_turn = fake_queue
    reply = run(main.MCAgentPlugin._autonomy_decide(plugin, "t-1", "node-1", "PROMPT"))
    assert reply == ModelReply("SAY hi", 3, 4)
    assert "t-1" not in plugin._autonomy_waiters
    assert plugin._mc_turn_busy is True


def test_autonomy_decide_releases_turn_when_queue_fails():
    main = _load_plugin_main()
    plugin = make_plugin(main)

    async def failing_queue(turn_id, prompt, server_id):
        raise RuntimeError("queue down")

    plugin._queue_autonomy_turn = failing_queue
    with pytest.raises(RuntimeError):
        run(main.MCAgentPlugin._autonomy_decide(plugin, "t-1", "node-1", "PROMPT"))
    assert plugin._mc_turn_busy is False
    assert plugin._mc_turn_idle.is_set()


def test_on_agent_done_delays_release_and_turn_decorated_releases_after_segments():
    main = _load_plugin_main()
    plugin = make_plugin(main)
    qq_event = SimpleNamespace(
        get_platform_id=lambda: "default",
        get_extra=lambda key=None, default=None: default,
    )

    async def scenario():
        old_settle = main.MC_TURN_SETTLE_SECONDS
        main.MC_TURN_SETTLE_SECONDS = 0.01
        try:
            plugin._begin_mc_turn()
            await main.MCAgentPlugin.on_agent_done(plugin, qq_event)
            assert plugin._mc_turn_busy is True
            await main.MCAgentPlugin.on_agent_done(plugin, FakeEvent())
            assert plugin._mc_turn_busy is True, "on_agent_done 不能立刻释放，要等整轮收尾"
            await asyncio.sleep(0.05)
            assert plugin._mc_turn_busy is False
            assert plugin._mc_turn_idle.is_set()
        finally:
            main.MC_TURN_SETTLE_SECONDS = old_settle

        plugin._begin_mc_turn()
        await main.MCAgentPlugin.on_turn_decorated(plugin, qq_event)
        assert plugin._mc_turn_busy is True
        await main.MCAgentPlugin.on_turn_decorated(plugin, FakeEvent())
        assert plugin._mc_turn_busy is False
        assert plugin._mc_turn_idle.is_set()

    run(scenario())


def test_maybe_run_autonomy_skips_while_mc_turn_busy(tmp_path, monkeypatch):
    main = _load_plugin_main()
    plugin, seen, state = make_autonomy_plugin(main, tmp_path, monkeypatch=monkeypatch)
    plugin._begin_mc_turn()
    run(main.MCAgentPlugin._maybe_run_autonomy(plugin))
    assert seen["decide"] == 0
    plugin._end_mc_turn()
    run(main.MCAgentPlugin._maybe_run_autonomy(plugin))
    assert seen["decide"] == 1
    state.close()


def test_execute_decision_submits_autonomous_task():
    main = _load_plugin_main()
    calls = []

    class FakeSkills:
        async def submit_task(self, *args, **kwargs):
            calls.append((args, kwargs))
            return "已提交任务"

    plugin = make_plugin(main, skills=FakeSkills())
    decision = AutonomyDecision(action=ACTION_TASK, task="woodcut.gather", params={"region": "yard"})
    run(main.MCAgentPlugin._execute_autonomy_decision(plugin, decision))
    assert calls == [
        (
            ("woodcut.gather", {"region": "yard"}),
            {
                "requester": "autonomy",
                "origin_kind": "autonomous",
                "origin_ref": "",
                "source": "autonomous",
                "priority": AUTONOMOUS_PRIORITY,
            },
        )
    ]
    assert any(r.get("kind") == "autonomy.action" and r.get("action") == "task" for r in plugin.audit.records)


def test_execute_decision_go_place_uses_run_do():
    main = _load_plugin_main()
    calls = []

    class FakeSkills:
        async def run_do(self, *args, **kwargs):
            calls.append((args, kwargs))
            return "已到达"

    plugin = make_plugin(main, skills=FakeSkills())
    decision = AutonomyDecision(action=ACTION_GO_PLACE, place="松林站")
    run(main.MCAgentPlugin._execute_autonomy_decision(plugin, decision))
    assert calls[0][0] == ("go_to", {"place": "松林站"})
    assert calls[0][1]["source"] == "autonomous"
    assert calls[0][1]["priority"] == AUTONOMOUS_PRIORITY
    assert calls[0][1]["origin_kind"] == ""


def test_execute_decision_say_respects_speak_switches():
    main = _load_plugin_main()

    class FakeSkills:
        def __init__(self):
            self.said = []

        async def say(self, text):
            self.said.append(text)
            return "已发送"

    skills = FakeSkills()
    plugin = make_plugin(main, skills=skills)
    run(main.MCAgentPlugin._execute_autonomy_decision(plugin, AutonomyDecision(action=ACTION_SAY, text="大家早")))
    assert skills.said == ["大家早"]

    plugin2 = make_plugin(
        main,
        cfg=_cfg(autonomy={"enabled": True, "speak_mc": False, "speak_qq": True}),
        skills=skills,
    )
    sent = []

    async def fake_send(umo, text):
        sent.append((umo, text))
        return True

    plugin2._send_task_notification_qq = fake_send
    run(main.MCAgentPlugin._execute_autonomy_decision(plugin2, AutonomyDecision(action=ACTION_SAY, text="私聊")))
    assert skills.said == ["大家早"]
    assert sent == [("ops-1:FriendMessage:ops-openid-owner", "私聊")]


def test_execute_decision_silent_and_abandon_do_nothing():
    main = _load_plugin_main()
    calls = []

    class FakeSkills:
        async def say(self, text):
            calls.append(("say", text))

        async def submit_task(self, *args, **kwargs):
            calls.append(("task", args))

        async def run_do(self, *args, **kwargs):
            calls.append(("do", args))

    plugin = make_plugin(main, skills=FakeSkills())
    run(main.MCAgentPlugin._execute_autonomy_decision(plugin, AutonomyDecision(action=ACTION_SILENT)))
    run(
        main.MCAgentPlugin._execute_autonomy_decision(
            plugin, AutonomyDecision(action="abandon", reason="不在白名单")
        )
    )
    assert calls == []
    actions = [r.get("action") for r in plugin.audit.records if r.get("kind") == "autonomy.action"]
    assert actions == ["silent", "abandon"]


# ------------------------------------------------------------------ trigger loop


class FakeLink:
    def __init__(self):
        self.session = SimpleNamespace(node_id="node-1", server_name="测试服")
        self.players = [{"name": "Alex", "is_bot": False}, {"name": "mono", "is_bot": True}]

    def is_connected(self):
        return True

    async def request(self, method, params=None, timeout=5.0):
        if method == "players.list":
            return {"players": list(self.players)}
        return {}


class FakeRuntimeSkills:
    def __init__(self):
        self.submitted = []
        self.said = []
        self.status = {
            "state": "connected",
            "connected": True,
            "username": "mono",
            "self": {"x": 0.0, "y": 64.0, "z": 0.0, "health": 20, "food": 20},
        }

    async def probe_status(self, timeout=1.0):
        return self.status

    async def task_names(self):
        return ["woodcut.gather"]

    async def task_catalog(self):
        return "woodcut.gather：伐木"

    async def all_places(self):
        return [{"name": "松林站", "x": 1, "y": 64, "z": 1, "range": 1}]

    async def submit_task(self, *args, **kwargs):
        self.submitted.append((args, kwargs))
        return "已提交任务"

    async def run_do(self, *args, **kwargs):
        return "已到达"

    async def say(self, text):
        self.said.append(text)
        return "已发送"


def make_autonomy_plugin(main, tmp_path, *, reply="TASK woodcut.gather {}", monkeypatch, cfg=None):
    cfg = cfg or _cfg()
    state = StateStore(tmp_path / "mono-a.sqlite3")
    budget = BudgetManager(state, daily_limit=500000)
    runner = AutonomyRunner(cfg.autonomy, budget)
    tasks = TaskManager(state, clock=lambda: 1000.0)
    skills = FakeRuntimeSkills()
    plugin = make_plugin(
        main,
        cfg=cfg,
        skills=skills,
        tasks=tasks,
        autonomy=runner,
        link=FakeLink(),
    )
    plugin.budget = budget
    seen = {"contexts": [], "decide": 0}

    async def fake_decide(turn_id, server_id, context):
        seen["decide"] += 1
        seen["contexts"].append(context)
        return ModelReply(reply, 100, 20)

    plugin._autonomy_decide = fake_decide
    monkeypatch.setattr(main.mc_platform, "current_mc_platform", lambda: object())
    return plugin, seen, state


def test_maybe_run_autonomy_executes_task_decision(tmp_path, monkeypatch):
    main = _load_plugin_main()
    plugin, seen, state = make_autonomy_plugin(main, tmp_path, monkeypatch=monkeypatch)
    run(main.MCAgentPlugin._maybe_run_autonomy(plugin))
    assert seen["decide"] == 1
    assert "【自主活动回合】" in seen["contexts"][0]
    assert plugin.skills.submitted[0][0] == ("woodcut.gather", {})
    assert plugin.skills.submitted[0][1]["source"] == "autonomous"
    assert plugin.skills.submitted[0][1]["priority"] == AUTONOMOUS_PRIORITY
    assert plugin.autonomy.state.turns == 1
    assert any(r.get("kind") == "autonomy.turn" and r.get("ran") is True for r in plugin.audit.records)
    state.close()


def test_maybe_run_autonomy_skips_when_user_task_active_or_disabled(tmp_path, monkeypatch):
    main = _load_plugin_main()
    plugin, seen, state = make_autonomy_plugin(main, tmp_path, monkeypatch=monkeypatch)
    plugin.tasks.submit(task_id="u1", source="user", requester="Alex", goal="task:x", action_scope="task")
    plugin.tasks.start("u1", skill_version="1")
    run(main.MCAgentPlugin._maybe_run_autonomy(plugin))
    assert seen["decide"] == 0
    state.close()

    disabled_cfg = _cfg(autonomy={"enabled": False})
    plugin2, seen2, state2 = make_autonomy_plugin(
        main, tmp_path / "b", monkeypatch=monkeypatch, cfg=disabled_cfg
    )
    plugin2.autonomy.config = disabled_cfg.autonomy
    run(main.MCAgentPlugin._maybe_run_autonomy(plugin2))
    assert seen2["decide"] == 0
    state2.close()

    plugin3, seen3, state3 = make_autonomy_plugin(main, tmp_path / "c", monkeypatch=monkeypatch)
    assert plugin3.tasks.submit(
        task_id="a1", source="autonomous", requester="autonomy", goal="task:x", action_scope="task"
    ).ok
    plugin3.tasks.start("a1", skill_version="1")
    plugin3.tasks.pause("a1", "被抢占")
    plugin3.tasks.set_run_status("a1", "suspended")
    run(main.MCAgentPlugin._maybe_run_autonomy(plugin3))
    assert seen3["decide"] == 0
    state3.close()


def test_maybe_run_autonomy_uses_task_finished_trigger_after_previous_turn(tmp_path, monkeypatch):
    main = _load_plugin_main()
    plugin, seen, state = make_autonomy_plugin(main, tmp_path, monkeypatch=monkeypatch)
    plugin.autonomy.state.last_turn_at = 900.0
    task = plugin.tasks.submit(
        task_id="t1", source="user", requester="Alex", goal="task:x", action_scope="task"
    )
    assert task.ok
    plugin.tasks.start("t1", skill_version="1")
    plugin.tasks.apply_run_result("t1", status="succeeded")
    recent = plugin._latest_finished_task(plugin.autonomy)
    assert recent is not None and recent["task_id"] == "t1"
    state.close()


def test_autonomy_context_note_states_autonomy_turn():
    note = build_llm_context(
        is_private=False,
        owner_name="Owner",
        autonomy=True,
        mc_server="测试服",
    )
    assert "自主活动回合" in note and "测试服" in note
    assert "不是玩家发来的消息" in note
    assert "MC 公屏会话" not in note
