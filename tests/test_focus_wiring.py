"""专注模式主流程接线：专注回合、连续失败暂停、轮数上限、工具动作与不回归。"""

import asyncio
import types
from types import SimpleNamespace

from mcagent.autonomy import AUTONOMOUS_PRIORITY, AutonomyRunner, ModelReply
from mcagent.budget import BudgetManager
from mcagent.focus import FOCUS_COMPLETED, FOCUS_PAUSED, FOCUS_ACTIVE, FOCUS_STOPPED, FocusManager
from mcagent.state import StateStore
from mcagent.tasks import TaskManager

from test_autonomy_wiring import FakeLink, FakeRuntimeSkills, _cfg, _load_plugin_main, make_plugin


def run(coro):
    return asyncio.run(coro)


class FakeClock:
    def __init__(self, ts=1000.0):
        self.now = ts

    def __call__(self):
        return self.now


def make_focus_plugin(main, tmp_path, monkeypatch, *, reply="SILENT", cfg=None, focus_enabled=True, clock=None):
    clock = clock or FakeClock()
    autonomy_cfg = {
        "enabled": True,
        "require_players": True,
        "idle_minutes": 10,
        "allowed_tasks": ["woodcut.gather"],
        "speak_mc": True,
        "speak_qq": False,
        "focus_enabled": focus_enabled,
        "focus_max_turns": 20,
        "focus_max_minutes": 120,
        "focus_failure_limit": 3,
    }
    cfg = cfg or _cfg(autonomy=autonomy_cfg)
    state = StateStore(tmp_path / "mono-a.sqlite3")
    budget = BudgetManager(state, daily_limit=500000, clock=clock)
    runner = AutonomyRunner(cfg.autonomy, budget, clock=clock)
    tasks = TaskManager(state, clock=clock)
    skills = FakeRuntimeSkills()
    plugin = make_plugin(main, cfg=cfg, skills=skills, tasks=tasks, autonomy=runner, link=FakeLink())
    plugin.budget = budget
    plugin.focus = FocusManager(
        tmp_path / "focus.json", config=cfg.autonomy, clock=clock, audit=plugin.audit
    )
    for name in (
        "_handle_focus_round",
        "_focus_speak",
        "_run_focus_action",
        "_focus_turn_kind",
        "_quiet_tool_status",
        "_focus_wake_model",
        "_notify_focus_paused",
        "_pause_focus",
        "_focus_game_busy",
        "_handle_focus_after_turn",
        "on_llm_request",
        "on_autonomy_result",
        "on_agent_done",
        "_mc_server",
        "_latest_finished_task",
        "_has_suspended_task",
        "_autonomy_players",
        "_autonomy_audit",
        "_warn_mc_chat_once",
        "_platform_load_pending",
    ):
        setattr(plugin, name, types.MethodType(getattr(main.MCAgentPlugin, name), plugin))
    seen = {"contexts": [], "decide": 0}
    replies = reply if isinstance(reply, list) else [reply]

    async def fake_decide(turn_id, server_id, context):
        seen["decide"] += 1
        seen["contexts"].append(context)
        item = replies[min(seen["decide"] - 1, len(replies) - 1)]
        if isinstance(item, Exception):
            raise item
        return ModelReply(item, 100, 20)

    plugin._autonomy_decide = fake_decide
    plugin._candidate_user_ids = main.MCAgentPlugin._candidate_user_ids
    plugin._candidate_unified_uid = main.MCAgentPlugin._candidate_unified_uid
    monkeypatch.setattr(main.mc_platform, "current_mc_platform", lambda: object())
    return plugin, seen, state, clock


def test_focus_round_context_note_and_silent_or_plain_does_not_speak(tmp_path, monkeypatch):
    main = _load_plugin_main()
    plugin, seen, state, clock = make_focus_plugin(
        main,
        tmp_path,
        monkeypatch,
        reply=["NOTE 先看看情况\nSILENT", "普通的一句话\nTELL 大家晚上好", "我想想下一步"],
    )
    assert plugin.focus.set_goal("在村子里建一个能住的家").ok

    run(main.MCAgentPlugin._maybe_run_autonomy(plugin))
    ctx = seen["contexts"][0]
    assert "【专注目标】" in ctx and "在村子里建一个能住的家" in ctx
    assert "NOTE" in ctx and "DONE" in ctx and "TELL" in ctx
    assert "剩余" not in ctx and "Token" not in ctx
    focus = plugin.focus.current()
    assert focus["turns"] == 1 and focus["notes"][-1]["text"] == "先看看情况"
    assert plugin.skills.said == [], "SILENT 与 NOTE 不会主动对玩家说话"

    clock.now += 600
    run(main.MCAgentPlugin._maybe_run_autonomy(plugin))
    assert plugin.skills.said == ["大家晚上好"], "只有 SAY/TELL 才主动发言"
    assert plugin.focus.current()["failure_count"] == 0
    assert plugin.focus.current()["notes"][-1]["text"].startswith("普通的一句话")

    clock.now += 600
    run(main.MCAgentPlugin._maybe_run_autonomy(plugin))
    assert plugin.skills.said == ["大家晚上好"], "普通文字只作笔记，不发公屏/QQ"
    focus = plugin.focus.current()
    assert focus["turns"] == 3 and focus["failure_count"] == 1
    assert "我想想下一步" in focus["notes"][-1]["text"]
    state.close()


def test_focus_done_completes_speaks_summary_and_returns_to_normal_autonomy(tmp_path, monkeypatch):
    main = _load_plugin_main()
    plugin, seen, state, clock = make_focus_plugin(
        main, tmp_path, monkeypatch, reply=["NOTE 做好了\nDONE 房子已经盖好了", "SILENT"]
    )
    plugin.focus.set_goal("盖房子")
    run(main.MCAgentPlugin._maybe_run_autonomy(plugin))
    focus = plugin.focus.current()
    assert focus["status"] == FOCUS_COMPLETED
    assert focus["summary"] == "房子已经盖好了"
    assert focus["notes"][-1]["text"] == "房子已经盖好了"
    assert plugin.skills.said == ["房子已经盖好了"]
    assert any(r.get("kind") == "focus.completed" for r in plugin.audit.records)
    assert any(r.get("kind") == "focus.completed_notice" for r in plugin.audit.records)

    clock.now += 600
    run(main.MCAgentPlugin._maybe_run_autonomy(plugin))
    assert seen["decide"] == 2
    assert "【专注目标】" not in seen["contexts"][1]
    assert "【自主活动回合】" in seen["contexts"][1]
    assert plugin.focus.current()["turns"] == 1
    state.close()


def test_focus_failure_limit_pauses_and_speaks_fixed_reminder(tmp_path, monkeypatch):
    main = _load_plugin_main()
    cfg = _cfg(
        autonomy={
            "enabled": True,
            "require_players": True,
            "idle_minutes": 10,
            "allowed_tasks": ["woodcut.gather"],
            "speak_mc": True,
            "speak_qq": False,
            "focus_enabled": True,
            "focus_failure_limit": 2,
        }
    )
    plugin, seen, state, clock = make_focus_plugin(
        main, tmp_path, monkeypatch, cfg=cfg, reply=["我还在想", "还是没想好", "不该再调用"]
    )
    plugin.focus.set_goal("盖房子")

    run(main.MCAgentPlugin._maybe_run_autonomy(plugin))
    assert plugin.focus.current()["failure_count"] == 1
    assert plugin.skills.said == []

    clock.now += 600
    run(main.MCAgentPlugin._maybe_run_autonomy(plugin))
    assert "已经连续失败 1 次，先换个做法或缩小目标" in seen["contexts"][1]
    focus = plugin.focus.current()
    assert focus["status"] == FOCUS_PAUSED and focus["failure_count"] == 2
    assert len(plugin.skills.said) == 1
    reminder = plugin.skills.said[0]
    assert "盖房子" in reminder and "2 次" in reminder and "连续失败" in reminder
    assert any(r.get("kind") == "focus.reminder" for r in plugin.audit.records)
    assert any(r.get("kind") == "focus.paused" and r.get("trigger") == "failure_limit"
               for r in plugin.audit.records)

    clock.now += 600
    run(main.MCAgentPlugin._maybe_run_autonomy(plugin))
    assert seen["decide"] == 2, "暂停后不再自动触发专注回合"
    assert len(plugin.skills.said) == 1
    state.close()


def test_focus_model_unavailable_counts_as_failure(tmp_path, monkeypatch):
    main = _load_plugin_main()
    plugin, seen, state, clock = make_focus_plugin(
        main, tmp_path, monkeypatch, reply=[RuntimeError("provider down")]
    )
    plugin.focus.set_goal("盖房子")
    run(main.MCAgentPlugin._maybe_run_autonomy(plugin))
    focus = plugin.focus.current()
    assert focus["failure_count"] == 1
    assert "模型不可用" in focus["notes"][-1]["text"]
    assert plugin.skills.said == []
    state.close()


def test_focus_turn_limit_pauses_before_next_round_and_resume_resets(tmp_path, monkeypatch):
    main = _load_plugin_main()
    cfg = _cfg(
        autonomy={
            "enabled": True,
            "require_players": True,
            "idle_minutes": 10,
            "allowed_tasks": ["woodcut.gather"],
            "speak_mc": True,
            "speak_qq": False,
            "focus_enabled": True,
            "focus_max_turns": 1,
            "focus_max_minutes": 120,
        }
    )
    plugin, seen, state, clock = make_focus_plugin(
        main, tmp_path, monkeypatch, cfg=cfg, reply=["SILENT", "SILENT", "SILENT"]
    )
    plugin.focus.set_goal("盖房子")
    run(main.MCAgentPlugin._maybe_run_autonomy(plugin))
    assert seen["decide"] == 1 and plugin.focus.current()["turns"] == 1

    clock.now += 600
    run(main.MCAgentPlugin._maybe_run_autonomy(plugin))
    assert seen["decide"] == 1, "达到轮数上限后不再调用模型"
    focus = plugin.focus.current()
    assert focus["status"] == FOCUS_PAUSED and "1 轮" in focus["reason"]
    assert len(plugin.skills.said) == 1 and "1 轮" in plugin.skills.said[0]
    assert any(r.get("kind") == "focus.limit_paused" for r in plugin.audit.records)

    assert plugin.focus.resume().ok
    resumed = plugin.focus.current()
    assert resumed["turns"] == 0 and resumed["failure_count"] == 0
    assert resumed["started_at"] == clock.now
    clock.now += 600
    run(main.MCAgentPlugin._maybe_run_autonomy(plugin))
    assert seen["decide"] == 2
    assert plugin.focus.current()["turns"] == 1
    state.close()


def test_focus_time_limit_pauses_before_model(tmp_path, monkeypatch):
    main = _load_plugin_main()
    cfg = _cfg(
        autonomy={
            "enabled": True,
            "require_players": True,
            "idle_minutes": 10,
            "allowed_tasks": ["woodcut.gather"],
            "speak_mc": True,
            "speak_qq": False,
            "focus_enabled": True,
            "focus_max_minutes": 1,
        }
    )
    plugin, seen, state, clock = make_focus_plugin(main, tmp_path, monkeypatch, cfg=cfg)
    plugin.focus.set_goal("盖房子")
    clock.now += 600
    run(main.MCAgentPlugin._maybe_run_autonomy(plugin))
    assert seen["decide"] == 0
    focus = plugin.focus.current()
    assert focus["status"] == FOCUS_PAUSED and "1 分钟" in focus["reason"]
    assert "1 分钟" in plugin.skills.said[0]
    state.close()


def test_focus_paused_skips_and_no_active_focus_keeps_original_behavior(tmp_path, monkeypatch):
    main = _load_plugin_main()
    plugin, seen, state, clock = make_focus_plugin(main, tmp_path, monkeypatch, reply="SILENT")
    plugin.focus.set_goal("盖房子")
    plugin.focus.pause("玩家暂停")
    run(main.MCAgentPlugin._maybe_run_autonomy(plugin))
    assert seen["decide"] == 0, "已暂停时不再自动触发"

    plugin.focus.stop("叫停")
    assert plugin.focus.current()["status"] == FOCUS_STOPPED
    run(main.MCAgentPlugin._maybe_run_autonomy(plugin))
    assert seen["decide"] == 1
    assert "【专注目标】" not in seen["contexts"][0]
    assert "【自主活动回合】" in seen["contexts"][0]
    assert plugin.skills.said == [], "叫停后不补发提醒"
    state.close()

    plugin2, seen2, state2, clock2 = make_focus_plugin(
        main, tmp_path / "off", monkeypatch, reply="TASK woodcut.gather {}", focus_enabled=False
    )
    plugin2.focus.set_goal("专注关闭时不应生效")
    run(main.MCAgentPlugin._maybe_run_autonomy(plugin2))
    assert "【专注目标】" not in seen2["contexts"][0]
    assert plugin2.skills.submitted[0][1]["source"] == "autonomous"
    assert plugin2.skills.submitted[0][1]["priority"] == AUTONOMOUS_PRIORITY
    state2.close()


def test_focus_tools_set_status_pause_resume_stop_and_disabled(tmp_path):
    main = _load_plugin_main()

    def make_tool_plugin(focus_enabled=True):
        cfg = SimpleNamespace(
            features=SimpleNamespace(tools=True, approval=True),
            link=SimpleNamespace(request_timeout_seconds=2.0),
            owner_name="Owner",
            approval=SimpleNamespace(ttl_seconds=60),
            admins=[],
            autonomy=SimpleNamespace(focus_enabled=focus_enabled, focus_max_turns=20,
                                     focus_max_minutes=120, focus_failure_limit=3),
        )
        plugin = object.__new__(main.MCAgentPlugin)
        plugin.cfg = cfg
        plugin.router = SimpleNamespace(is_llm=lambda _adapter_id: True)
        plugin.identity = SimpleNamespace(
            select_for_names=lambda names: SimpleNamespace(kind="online", mc_name="")
        )
        plugin.link = FakeLink()
        plugin.skills = object()
        plugin.audit = SimpleNamespace(write=lambda _r: None)
        plugin.approval_flow = None
        plugin.conversation = None
        plugin.state = None
        plugin._last_stop_task = None
        plugin.focus = FocusManager(tmp_path / "focus.json", config=cfg.autonomy)
        plugin._resolve_actor = lambda _event: SimpleNamespace(
            user_id="u1", role="admin", mc_names=[], name="Owner"
        )
        return plugin

    event = SimpleNamespace(get_platform_id=lambda: "llm-1", get_sender_id=lambda: "u1")
    plugin = make_tool_plugin()
    assert "当前没有长期目标" in run(plugin.mc_character(event, action="focus_status"))
    out = run(plugin.mc_character(event, action="focus_set", args={"goal": "盖房子", "max_turns": 5}))
    assert "已设置长期目标" in out
    status = run(plugin.mc_character(event, action="focus_status"))
    assert "长期目标：盖房子" in status and "状态：进行中" in status and "轮数：0" in status
    assert "拒绝" in run(plugin.mc_character(event, action="focus_set", args={"goal": "第二个"}))

    assert "已暂停" in run(plugin.mc_character(event, action="focus_pause", args={"reason": "玩家暂停"}))
    assert plugin.focus.current()["status"] == FOCUS_PAUSED
    assert "已恢复" in run(plugin.mc_character(event, action="focus_resume"))
    assert plugin.focus.current()["status"] == FOCUS_ACTIVE
    assert "已叫停" in run(plugin.mc_character(event, action="focus_stop", args={"reason": "不要了"}))
    assert plugin.focus.current()["status"] == FOCUS_STOPPED
    assert plugin.focus.current()["reason"] == "不要了"

    bad = run(plugin.mc_character(event, action="focus_set", args={"goal": "越界", "max_turns": 101}))
    assert "拒绝" in bad and "1–100" in bad

    disabled = make_tool_plugin(focus_enabled=False)
    assert "专注模式未启用" in run(disabled.mc_character(event, action="focus_status"))
    assert "专注模式未启用" in run(disabled.mc_character(event, action="focus_set", args={"goal": "x"}))
    assert "专注模式未启用" in run(disabled.mc_character(event, action="focus_stop"))


def test_focus_recent_autonomous_task_failure_counts_and_accepted_submit_clears(tmp_path, monkeypatch):
    main = _load_plugin_main()
    plugin, seen, state, clock = make_focus_plugin(
        main, tmp_path, monkeypatch, reply=["TASK woodcut.gather {}", "SILENT", "TASK woodcut.gather {}"]
    )
    plugin.focus.set_goal("盖房子")
    run(main.MCAgentPlugin._maybe_run_autonomy(plugin))
    assert plugin.focus.current()["failure_count"] == 0
    assert len(plugin.skills.submitted) == 1

    clock.now += 600
    assert plugin.tasks.submit(
        task_id="auto-1", source="autonomous", requester="autonomy",
        goal="task:woodcut.gather", action_scope="task",
    ).ok
    assert plugin.tasks.start("auto-1", skill_version="1").ok
    plugin.tasks.apply_run_result("auto-1", status="failed", reason="no_path")
    run(main.MCAgentPlugin._maybe_run_autonomy(plugin))
    assert plugin.focus.current()["failure_count"] == 1, "自主任务失败计入连续失败"

    clock.now += 600
    run(main.MCAgentPlugin._maybe_run_autonomy(plugin))
    assert plugin.focus.current()["failure_count"] == 0, "提交被受理清零连续失败"
    state.close()


def test_focus_notify_failure_only_audits_and_keeps_state(tmp_path, monkeypatch):
    main = _load_plugin_main()
    plugin, seen, state, clock = make_focus_plugin(
        main, tmp_path, monkeypatch, reply="NOTE 做好了\nDONE 房子盖好了"
    )

    async def boom(_text):
        raise RuntimeError("platform down")

    plugin.skills.say = boom
    plugin.focus.set_goal("盖房子")
    run(main.MCAgentPlugin._maybe_run_autonomy(plugin))
    assert plugin.focus.current()["status"] == FOCUS_COMPLETED
    assert any(r.get("kind") == "focus.notify.failed" for r in plugin.audit.records)
    state.close()


class FocusEvent:
    def __init__(self, *, autonomy_turn="", adapter_id="llm-1", extras=None, umo="llm-1:FriendMessage:u1"):
        self._autonomy_turn = autonomy_turn
        self.adapter_id = adapter_id
        self.extras = dict(extras or {})
        self.unified_msg_origin = umo
        self.source = "plugin" if autonomy_turn else ""
        self.source_id = f"mcagent_autonomy:{autonomy_turn}" if autonomy_turn else ""
        self.sent = []
        self.result = None
        self.cleared = False

    def get_platform_id(self):
        return self.adapter_id

    def get_sender_id(self):
        return "u1"

    def get_sender_name(self):
        return "Owner"

    def is_private_chat(self):
        return True

    def get_group_id(self):
        return ""

    def get_extra(self, key=None, default=None):
        if key == "mcagent_autonomy":
            return self._autonomy_turn or default
        if key is None:
            return dict(self.extras)
        return self.extras.get(key, default)

    def set_extra(self, key, value):
        self.extras[key] = value

    async def send(self, message):
        self.sent.append(message)

    def get_result(self):
        return self.result

    def clear_result(self):
        self.cleared = True


class FakeToolSet2:
    def __init__(self, names):
        self.names = set(names)
        self.removed = []

    def remove_tool(self, name):
        self.removed.append(name)
        self.names.discard(name)


class FakeResult:
    def __init__(self, text):
        self.text = text
        self.chain = [SimpleNamespace(text=text)]

    def get_plain_text(self):
        return self.text


def test_focus_event_turn_injects_block_quiets_side_messages_and_saves_note(tmp_path, monkeypatch):
    main = _load_plugin_main()
    plugin, seen, state, clock = make_focus_plugin(main, tmp_path, monkeypatch)
    plugin.focus.set_goal("盖房子")
    event = FocusEvent(autonomy_turn="t-1")
    req = SimpleNamespace(
        system_prompt="BASE",
        func_tool=FakeToolSet2(["mc_place", "mc_do", "mc_status", "mc_observe", "mc_tell_user"]),
        extra_user_content_parts=[],
    )
    run(main.MCAgentPlugin.on_llm_request(plugin, event, req))
    parts = req.extra_user_content_parts
    assert parts, "专注块应以临时块注入"
    text = parts[0].text
    assert "总目标：盖房子" in text and "这一轮是游戏事件触发的" in text
    assert "文字回复不会发给用户" in text and "只作为你自己的笔记" in text
    assert "退出专注" in text
    assert "woodcut.gather" in text and "白名单" in text
    assert "mc_place" not in req.func_tool.names
    assert "mc_do" not in req.func_tool.names
    assert "mc_status" in req.func_tool.names and "mc_observe" in req.func_tool.names
    assert "mc_tell_user" in req.func_tool.names

    class Msg:
        def __init__(self, kind):
            self.type = kind

    async def scenario():
        await event.send(Msg("tool_call"))
        await event.send(Msg("reasoning"))
        await event.send(Msg("text"))
        assert len(event.sent) == 1 and event.sent[0].type == "text"

    run(scenario())

    event.result = FakeResult("先去砍树")
    run(main.MCAgentPlugin.on_autonomy_result(plugin, event))
    assert event.cleared is True
    assert plugin.focus.current()["note"] == "先去砍树"
    assert plugin.focus.current()["notes"][-1]["text"] == "先去砍树"
    state.close()


def test_focus_user_turn_keeps_reply_and_injects_user_block(tmp_path, monkeypatch):
    main = _load_plugin_main()
    plugin, seen, state, clock = make_focus_plugin(main, tmp_path, monkeypatch)
    plugin.focus.set_goal("盖房子")
    event = FocusEvent()
    req = SimpleNamespace(
        system_prompt="BASE",
        func_tool=FakeToolSet2(["mc_place", "mc_tell_user"]),
        extra_user_content_parts=[],
    )
    run(main.MCAgentPlugin.on_llm_request(plugin, event, req))
    text = req.extra_user_content_parts[0].text
    assert "这一轮是用户发来的消息：照常回复用户" in text
    assert "专注模式不受影响" in text
    assert "mc_tell_user" not in req.func_tool.names
    event.result = FakeResult("好的，我在盖房子")
    run(main.MCAgentPlugin.on_autonomy_result(plugin, event))
    assert event.cleared is False, "用户消息回合的回复照常发送"
    assert plugin.focus.current()["status"] == FOCUS_ACTIVE
    state.close()


def test_focus_idle_nudge_once_then_pause_and_acted_clears(tmp_path, monkeypatch):
    main = _load_plugin_main()
    plugin, seen, state, clock = make_focus_plugin(main, tmp_path, monkeypatch)
    plugin.focus.set_goal("盖房子")
    event = FocusEvent(autonomy_turn="t-1")
    event.set_extra("mcagent_focus_turn", True)
    wakes = []

    async def fake_wake(text):
        wakes.append(text)
        return True

    plugin._focus_wake_model = fake_wake
    plugin._focus_acted_turn = False
    run(main.MCAgentPlugin.on_agent_done(plugin, event))
    assert plugin.focus.current()["nudged"] == 1
    assert len(wakes) == 1 and "没有下达新目标" in wakes[0]
    assert plugin.focus.current()["status"] == FOCUS_ACTIVE

    event2 = FocusEvent(autonomy_turn="t-2")
    event2.set_extra("mcagent_focus_turn", True)
    run(main.MCAgentPlugin.on_agent_done(plugin, event2))
    focus = plugin.focus.current()
    assert focus["status"] == FOCUS_PAUSED and "两轮" in focus["reason"]

    # 恢复后下达目标会清零 nudged
    plugin.focus.resume()
    plugin.focus.mark_nudged()
    plugin._focus_acted_turn = True
    event3 = FocusEvent(autonomy_turn="t-3")
    event3.set_extra("mcagent_focus_turn", True)
    run(main.MCAgentPlugin.on_agent_done(plugin, event3))
    assert plugin.focus.current()["nudged"] == 0
    state.close()


def test_focus_tell_user_only_in_focus_wake_turn_and_not_spam(tmp_path, monkeypatch):
    main = _load_plugin_main()
    plugin, seen, state, clock = make_focus_plugin(main, tmp_path, monkeypatch)
    sent = []

    class Ctx:
        async def send_message(self, umo, chain):
            sent.append((umo, chain))
            return True

    plugin.context = Ctx()
    plugin.focus.set_goal("盖房子")
    event = FocusEvent(autonomy_turn="t-1", umo="llm-1:FriendMessage:u1")
    out = run(main.MCAgentPlugin.mc_tell_user(plugin, event, text="盖到一半了"))
    assert '"ok": true' in out and len(sent) == 1
    assert sent[0][0] == "llm-1:FriendMessage:u1"
    second = run(main.MCAgentPlugin.mc_tell_user(plugin, event, text="再说一句"))
    assert '"ok": false' in second and len(sent) == 1, "同一轮不刷屏"

    user_event = FocusEvent()
    denied = run(main.MCAgentPlugin.mc_tell_user(plugin, user_event, text="你好"))
    assert '"ok": false' in denied and "专注" in denied
    state.close()


def test_focus_failure_pause_notifies_model_via_wake(tmp_path, monkeypatch):
    main = _load_plugin_main()
    cfg = _cfg(
        autonomy={
            "enabled": True,
            "require_players": True,
            "idle_minutes": 10,
            "allowed_tasks": ["woodcut.gather"],
            "speak_mc": True,
            "speak_qq": False,
            "focus_enabled": True,
            "focus_failure_limit": 1,
        }
    )
    plugin, seen, state, clock = make_focus_plugin(
        main, tmp_path, monkeypatch, cfg=cfg, reply="我还在想"
    )
    plugin.focus.set_goal("盖房子")
    wakes = []

    async def fake_wake(text):
        wakes.append(text)
        return True

    plugin._focus_wake_model = fake_wake
    run(main.MCAgentPlugin._maybe_run_autonomy(plugin))
    assert plugin.focus.current()["status"] == FOCUS_PAUSED
    assert len(plugin.skills.said) == 1
    assert len(wakes) == 1 and "专注模式暂停了" in wakes[0]
    state.close()


def test_plain_turn_drops_silent_placeholder_reply(tmp_path, monkeypatch):
    main = _load_plugin_main()
    plugin, seen, state, clock = make_focus_plugin(main, tmp_path, monkeypatch)

    event = FocusEvent(adapter_id="mcagent_mc")
    event.result = FakeResult("  [SILENT] ")
    run(main.MCAgentPlugin.on_autonomy_result(plugin, event))
    assert event.cleared is True, "普通回合的 [SILENT] 占位不能原样发出去"
    assert any(r.get("kind") == "mc_chat.silent_dropped" for r in plugin.audit.records)

    event2 = FocusEvent(adapter_id="mcagent_mc")
    event2.result = FakeResult("收到，我在这儿")
    run(main.MCAgentPlugin.on_autonomy_result(plugin, event2))
    assert event2.cleared is False
    state.close()


def test_focus_block_lists_allowed_tasks_and_readonly_tools():
    from mcagent.focus import build_focus_block

    focus = {"objective": "盖房子", "fails": 0}
    block = build_focus_block(
        focus,
        wake_turn=True,
        failure_limit=2,
        allowed_tasks=["woodcut.gather", "move.to"],
        autonomy_turn=True,
    )
    assert "woodcut.gather、move.to" in block
    assert "白名单外的会被拒绝" in block
    assert "只开放只读观察工具 mc_status、mc_observe" in block
    event_turn = build_focus_block(focus, wake_turn=True, allowed_tasks=["woodcut.gather"])
    assert "也可以直接调用角色工具" in event_turn
    empty = build_focus_block(focus, wake_turn=True, allowed_tasks=[])
    assert "自主白名单为空" in empty
    user = build_focus_block(focus, wake_turn=False)
    assert "用户发来的消息" in user and "白名单" not in user


def test_focus_tool_sets_pauses_resumes_and_stops_goal(tmp_path, monkeypatch):
    main = _load_plugin_main()
    plugin, seen, state, clock = make_focus_plugin(main, tmp_path, monkeypatch)
    try:
        call = lambda **kw: run(main.MCAgentPlugin.mc_focus_end(plugin, None, **kw))
        assert "已设置长期目标" in call(action="set", goal="盖房子", max_turns=5)
        assert "长期目标：盖房子" in call(action="status")
        assert "已暂停" in call(action="pause", reason="先休息")
        assert "已恢复" in call(action="resume")
        assert '\"was_focused\": true' in call(action="stop", reason="不做了")
        assert "action 只能是" in call(action="bogus")
    finally:
        state.close()
