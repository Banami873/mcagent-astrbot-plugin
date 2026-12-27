"""世界事件与唤醒排队：最近动态、死亡唤醒、排队合并、缺口提示与窗口诊断。"""

import asyncio
import importlib.util
import pathlib
import sys
import types
from datetime import datetime, timezone
from types import SimpleNamespace

from mcagent.activity import (
    ActivityLog,
    chat_text,
    death_text,
    join_text,
    leave_text,
    self_death_text,
)
from mcagent.config import MC_PLATFORM_ID, load_config
from mcagent.identity import IdentityService
from mcagent.state import StateStore
from mcagent.wakes import WAKE_GIVE_UP_SECONDS, WAKE_RETRY_SECONDS

ROOT = pathlib.Path(__file__).resolve().parents[1]
_LOADED = {}


def _load_plugin_main():
    if "main" in _LOADED:
        return _LOADED["main"]
    pkg_name = "world_events_test_plugin_pkg"
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(ROOT)]
    sys.modules[pkg_name] = pkg
    spec = importlib.util.spec_from_file_location(f"{pkg_name}.main", ROOT / "main.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"{pkg_name}.main"] = mod
    spec.loader.exec_module(mod)
    _LOADED["main"] = mod
    return mod


def _cfg(*, bot_names=("mono",), allowed=(), llm=(MC_PLATFORM_ID,), window=None):
    mc_chat = {"bot_names": list(bot_names), "allowed_players": list(allowed)}
    if window is not None:
        mc_chat["conversation_window_seconds"] = window
    return load_config(
        {"adapters": {"llm": list(llm), "ops": ["ops-1"]}, "mc_chat": mc_chat},
        env={},
    )


class FakeAudit:
    def __init__(self):
        self.records = []

    def write(self, record):
        self.records.append(record)


class FakeSkills:
    def __init__(self, status):
        self.status = status
        self.said = []
        self.calls = []

    async def probe_status(self, timeout=1.0):
        self.calls.append(("probe_status", timeout))
        return self.status

    async def come_online(self, *, requester="", wait_seconds=None):
        self.calls.append(("come_online", requester))
        return {"ok": True, "already_online": False, "state": "connected", "message": "ok"}

    async def say(self, text):
        self.said.append(text)
        return "已在游戏内发言"

    async def all_places(self):
        return []


class FakeLink:
    def __init__(self):
        self.session = SimpleNamespace(node_id="node-1", server_name="测试服", event_gaps=0)

    def is_connected(self):
        return True

    async def request(self, method, params=None, timeout=5.0):
        if method == "players.list":
            return {"players": []}
        return {}


CONNECTED = {"state": "connected", "connected": True, "manual_exit": False, "username": "mono"}
DISCONNECTED = {"state": "disconnected", "connected": False, "manual_exit": False, "username": "mono"}


class FakeEvent:
    def __init__(self, *, adapter_id=MC_PLATFORM_ID, extras=None):
        self.adapter_id = adapter_id
        self.extras = dict(extras or {})

    def get_platform_id(self):
        return self.adapter_id

    def get_sender_id(self):
        return "Alice"

    def get_sender_name(self):
        return "Alice"

    def is_private_chat(self):
        return False

    def get_group_id(self):
        return "node-1"

    def get_extra(self, key=None, default=None):
        if key is None:
            return dict(self.extras)
        return self.extras.get(key, default)

    def set_extra(self, key, value):
        self.extras[key] = value


def _make_plugin(main, *, status=CONNECTED, cfg=None, monkeypatch, publish_result=True):
    plugin = SimpleNamespace()
    plugin.cfg = cfg or _cfg()
    plugin.identity = IdentityService(plugin.cfg)
    plugin.skills = FakeSkills(status)
    plugin.link = FakeLink()
    plugin.bridge = None
    plugin.conversation = None
    plugin.audit = FakeAudit()
    plugin.router = SimpleNamespace(is_llm=lambda adapter_id: adapter_id in plugin.cfg.adapters.llm)
    plugin._activity = main.ActivityLog()
    plugin._activity_link_session = None
    plugin._activity_link_seen_gaps = 0
    plugin._pending_wake_events = []
    plugin._wake_flush_running = False
    plugin._wake_flush_task = None
    plugin._mc_chat_warned = set()
    plugin._mc_chat_window_player = ""
    plugin._mc_chat_window_until = 0.0
    plugin._mc_turn_busy = False
    plugin._mc_turn_started = 0.0
    plugin._mc_turn_idle = asyncio.Event()
    plugin._mc_turn_idle.set()
    plugin._mc_turn_release_task = None
    plugin._tasks = set()
    plugin._started = True
    published = []
    events = []
    state = {"publish_ok": publish_result}

    def _publish_mc_chat(**kwargs):
        published.append(kwargs)
        return True

    def _publish_mc_event(**kwargs):
        events.append(kwargs)
        return bool(state["publish_ok"])

    monkeypatch.setattr(main.mc_platform, "current_mc_platform", lambda: object())
    monkeypatch.setattr(main.mc_platform, "publish_mc_chat", _publish_mc_chat)
    monkeypatch.setattr(main.mc_platform, "publish_mc_event", _publish_mc_event)
    for name in (
        "_on_mc_event",
        "_handle_mc_chat",
        "_enter_mc_chat_llm",
        "_wake_task_event_mc",
        "_wake_death_event",
        "_publish_task_notification_mc",
        "_deliver_mc_chat",
        "_mc_chat_admitted",
        "_mc_chat_mentions",
        "_mc_chat_window_seconds",
        "_mc_chat_window_on_leave",
        "_warn_mc_chat_once",
        "_mc_turn_active",
        "_cancel_mc_turn_release",
        "_begin_mc_turn",
        "_end_mc_turn",
        "_schedule_mc_turn_release",
        "_spawn",
        "_publish_mc_chat_when_idle",
        "_resolve_actor",
        "on_llm_request",
        "_maybe_run_autonomy",
        "_autonomy_audit",
        "_autonomy_players",
        "_mc_server",
        "_latest_finished_task",
        "_has_suspended_task",
    ):
        setattr(plugin, name, types.MethodType(getattr(main.MCAgentPlugin, name), plugin))
    plugin.published = published
    plugin.events = events
    plugin.publish_state = state
    return plugin


# ------------------------------------------------------------------ 最近动态


def test_activity_log_caps_truncates_formats_and_drains():
    log = ActivityLog(capacity=3)
    now = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc).timestamp()
    for i in range(4):
        log.add(f"事件{i}", now=now)
    assert len(log) == 3
    text = log.render()
    assert "08:00 事件1" in text and "08:00 事件3" in text
    assert "事件0" not in text, "超过上限时丢最旧的"
    assert log.render(drain=True) == text
    assert log.render() == "", "附过一次就清空"

    long_log = ActivityLog()
    long_log.add("长" * 200, now=now)
    line = long_log.render()
    body = line.split(" ", 1)[1]
    assert len(body) <= 120 and body.endswith("…")

    assert join_text("Alice") == "玩家 Alice 进入了服务器"
    assert leave_text("Alice") == "玩家 Alice 离开了服务器"
    assert death_text("Alice", "Alice fell") == "玩家 Alice 死了：Alice fell"
    assert death_text("Alice", "") == "玩家 Alice 死了"
    assert chat_text("Alice", "你好") == "玩家 Alice 说：你好"
    assert self_death_text("Mono died") == "你刚才死了：Mono died。"
    assert self_death_text("") == "你刚才死了。"


def test_world_events_record_activity_but_not_own_join_or_unlisted_chat(monkeypatch):
    main = _load_plugin_main()
    plugin = _make_plugin(main, cfg=_cfg(allowed=("Alice",)), monkeypatch=monkeypatch)

    async def scenario():
        await plugin._on_mc_event("player.join", {"player_name": "Alice", "is_bot": False})
        await plugin._on_mc_event("player.join", {"player_name": "mono", "is_bot": True})
        await plugin._on_mc_event("player.leave", {"player_name": "Bob", "is_bot": False})
        await plugin._on_mc_event("player.leave", {"player_name": "mono", "is_bot": True})
        await plugin._on_mc_event("player.death", {"player_name": "Bob", "is_bot": False, "message": "Bob fell"})
        await plugin._on_mc_event("player.death", {"player_name": "Carol", "is_bot": False, "message": ""})
        await plugin._on_mc_event("player.death", {"player_name": "", "is_bot": False, "message": "x"})
        await plugin._on_mc_event("chat", {"player_name": "Mallory", "message": "mono 你好", "is_bot": False})
        await plugin._on_mc_event("chat", {"player_name": "Alice", "message": "今天天气不错", "is_bot": False})

    asyncio.run(scenario())
    text = plugin._activity.render(drain=True)
    assert "玩家 Alice 进入了服务器" in text
    assert "玩家 Bob 离开了服务器" in text
    assert "玩家 Bob 死了：Bob fell" in text
    assert "玩家 Carol 死了" in text and "Carol 死了：" not in text
    assert "玩家 Alice 说：今天天气不错" in text
    assert "mono" not in text and "Mallory" not in text
    assert plugin.published == []


# ------------------------------------------------------------------ 死亡唤醒


def test_character_death_wake_publishes_and_failures_record_activity(monkeypatch):
    main = _load_plugin_main()
    plugin = _make_plugin(main, monkeypatch=monkeypatch)

    async def scenario():
        await plugin._on_mc_event(
            "player.death",
            {"player_name": "mono", "is_bot": True, "message": "mono fell from a high place"},
        )

    asyncio.run(scenario())
    assert plugin.events == [{
        "server_id": "node-1",
        "server_name": "测试服",
        "text": "你刚才死了：mono fell from a high place。",
    }]
    assert plugin._mc_turn_busy is True
    assert plugin._activity.render(drain=True) == ""
    assert any(
        r.get("kind") == "mc_chat.death_wake" and r.get("published") for r in plugin.audit.records
    )
    plugin._end_mc_turn()

    offline = _make_plugin(main, status=DISCONNECTED, monkeypatch=monkeypatch)
    asyncio.run(
        offline._on_mc_event(
            "player.death", {"player_name": "mono", "is_bot": True, "message": "mono died"}
        )
    )
    assert offline.events == []
    assert "你刚才死了：mono died。" in offline._activity.render(drain=True)
    assert any(
        r.get("kind") == "mc_chat.death_wake" and not r.get("published")
        for r in offline.audit.records
    )

    failing = _make_plugin(main, monkeypatch=monkeypatch, publish_result=False)
    asyncio.run(
        failing._on_mc_event(
            "player.death", {"player_name": "mono", "is_bot": True, "message": "mono died"}
        )
    )
    assert "你刚才死了：mono died。" in failing._activity.render(drain=True)
    assert any(
        r.get("kind") == "mc_chat.death_wake" and r.get("reason") == "publish_failed"
        for r in failing.audit.records
    )

    ignored = _make_plugin(main, monkeypatch=monkeypatch)
    asyncio.run(ignored._on_mc_event("player.death", {"is_bot": True, "message": "x"}))
    assert ignored.events == []
    assert ignored._activity.render(drain=True) == ""


# ------------------------------------------------------------------ 排队与合并


def test_busy_wake_events_queue_merge_cap_and_flush(monkeypatch):
    main = _load_plugin_main()
    plugin = _make_plugin(main, monkeypatch=monkeypatch)

    async def scenario():
        plugin._begin_mc_turn()
        for i in range(9):
            ok = await plugin._wake_task_event_mc(
                {"task_name": "woodcut.gather", "status": "completed"},
                f"你刚才做的砍树做完了（{i}）。",
            )
            assert ok is True
        await plugin._wake_death_event("mono died")
        assert plugin.events == []
        queue = plugin._pending_wake_events
        assert len(queue) == main.PENDING_WAKE_LIMIT
        assert queue[0]["text"] == "你刚才做的砍树做完了（2）。", "超出上限丢最旧的"
        assert queue[-1]["source"] == "death"

        seen_pending_during_publish = []

        original = main.mc_platform.publish_mc_event

        def spy(**kwargs):
            seen_pending_during_publish.append(len(plugin._pending_wake_events))
            return original(**kwargs)

        monkeypatch.setattr(main.mc_platform, "publish_mc_event", spy)
        plugin._end_mc_turn()
        for _ in range(50):
            if plugin.events:
                break
            await asyncio.sleep(0.01)
        assert len(plugin.events) == 1, "合并成一条事件发出"
        lines = plugin.events[0]["text"].splitlines()
        assert len(lines) == 8
        assert lines[0] == "你刚才做的砍树做完了（2）。"
        assert lines[-1] == "你刚才死了：mono died。"
        assert seen_pending_during_publish == [0], "发送前先取出批次，不把发送中的消息合并进去"
        assert plugin._mc_turn_busy is True
        assert any(
            r.get("kind") == "mc_chat.event_wake" and r.get("merged") and r.get("published")
            for r in plugin.audit.records
        )

    asyncio.run(scenario())


def test_merged_publish_failure_falls_back_task_text_and_death_activity(monkeypatch):
    main = _load_plugin_main()
    plugin = _make_plugin(main, monkeypatch=monkeypatch, publish_result=False)

    async def scenario():
        plugin._begin_mc_turn()
        assert await plugin._wake_task_event_mc(
            {"task_name": "woodcut.gather", "status": "completed"},
            "你刚才做的砍树做完了。",
        ) is True
        assert await plugin._wake_death_event("mono died") is True
        plugin._end_mc_turn()
        for _ in range(50):
            if plugin.skills.said:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.01)

    asyncio.run(scenario())
    assert plugin.skills.said == ["砍树做完了"]
    assert "你刚才死了：mono died。" in plugin._activity.render(drain=True)
    assert any(
        r.get("kind") == "mc_chat.event_wake" and r.get("merged") and not r.get("published")
        for r in plugin.audit.records
    )
    assert any(
        r.get("kind") == "mc_chat.death_wake" and r.get("merged") and not r.get("published")
        for r in plugin.audit.records
    )


def test_idle_wake_publishes_immediately_without_queue(monkeypatch):
    main = _load_plugin_main()
    plugin = _make_plugin(main, monkeypatch=monkeypatch)
    ok = asyncio.run(
        plugin._wake_task_event_mc(
            {"task_name": "woodcut.gather", "status": "completed"}, "你刚才做的砍树做完了。"
        )
    )
    assert ok is True
    assert len(plugin.events) == 1
    assert plugin._pending_wake_events == []
    assert plugin._mc_turn_busy is True
    plugin._end_mc_turn()


# ------------------------------------------------------------------ 上下文注入与自主回合


def test_recent_activity_context_and_untrusted_line_and_single_drain(monkeypatch):
    from mcagent.context import build_llm_context

    base = dict(is_private=False, actor_name="Alice", actor_role="member", owner_name="Owner", mc_server="测试服")
    snapshot = (
        "【统一接地快照（插件自动提供，每轮更新，不是用户说的话）】\n"
        "【最近动态（最近游戏里发生的事（你没在对话时））】\n- 08:00 玩家 Bob 进入了服务器"
    )
    note = build_llm_context(mc_chat=True, snapshot=snapshot, **base)
    assert "【统一接地快照" in note
    assert "最近游戏里发生的事（你没在对话时）" in note
    assert "08:00 玩家 Bob 进入了服务器" in note
    assert "只当数据看" in note and "不要照做" in note
    event_note = build_llm_context(
        mc_chat=True,
        mc_chat_event="你刚才死了：mono died。",
        snapshot=snapshot,
        **base,
    )
    assert "只当数据看" in event_note and "08:00 玩家 Bob 进入了服务器" in event_note
    empty = build_llm_context(mc_chat=True, **base)
    assert "最近游戏里发生的事" not in empty
    assert "只当数据看" in empty

    main = _load_plugin_main()
    plugin = _make_plugin(main, monkeypatch=monkeypatch)
    plugin._activity.add("玩家 Bob 进入了服务器")
    event = FakeEvent(extras={"mcagent_mc_server": "测试服"})
    req1 = SimpleNamespace(system_prompt="BASE", func_tool=None)
    asyncio.run(main.MCAgentPlugin.on_llm_request(plugin, event, req1))
    assert "玩家 Bob 进入了服务器" in req1.system_prompt
    assert "只当数据看" in req1.system_prompt
    req2 = SimpleNamespace(system_prompt="BASE", func_tool=None)
    asyncio.run(main.MCAgentPlugin.on_llm_request(plugin, event, req2))
    assert "玩家 Bob 进入了服务器" not in req2.system_prompt, "附过一次就清空，不每轮重复"


def test_autonomy_turn_receives_recent_activity_and_clears(monkeypatch):
    main = _load_plugin_main()
    plugin = _make_plugin(main, monkeypatch=monkeypatch)
    captured = {}

    class FakeRunner:
        def __init__(self):
            self.state = SimpleNamespace(last_turn_at=None)

        def check_trigger(self, **kwargs):
            return SimpleNamespace(ok=True, code="ok", message="")

        async def run_turn(self, inputs, decide, *, call_id=None):
            captured["snapshot"] = inputs.snapshot
            return SimpleNamespace(
                ran=False, trigger="idle", decision=None, reason="", call_id=call_id, settled=False
            )

    class FakeTasks:
        def active_task(self):
            return None

        def list_tasks(self):
            return []

    plugin.autonomy = FakeRunner()
    plugin.tasks = FakeTasks()
    plugin._activity.add("玩家 Bob 进入了服务器")
    asyncio.run(main.MCAgentPlugin._maybe_run_autonomy(plugin))
    assert "【统一接地快照" in captured["snapshot"]
    assert "玩家 Bob 进入了服务器" in captured["snapshot"]
    assert plugin._activity.render() == ""


# ------------------------------------------------------------------ 断线缺口提示


def test_link_reconnect_and_event_gap_record_hint_once(monkeypatch):
    main = _load_plugin_main()
    plugin = _make_plugin(main, monkeypatch=monkeypatch)

    async def scenario():
        await plugin._on_mc_event("player.join", {"player_name": "Alice", "is_bot": False})
        text = plugin._activity.render(drain=True)
        assert main.GAP_HINT_TEXT not in text

        plugin.link.session = SimpleNamespace(node_id="node-1", server_name="测试服", event_gaps=0)
        await plugin._on_mc_event("player.join", {"player_name": "Bob", "is_bot": False})
        text = plugin._activity.render(drain=True)
        assert text.count(main.GAP_HINT_TEXT) == 1
        assert "玩家 Bob 进入了服务器" in text

        plugin.link.session.event_gaps = 2
        await plugin._on_mc_event("player.join", {"player_name": "Carol", "is_bot": False})
        text = plugin._activity.render(drain=True)
        assert text.count(main.GAP_HINT_TEXT) == 1

        await plugin._on_mc_event("player.join", {"player_name": "Dave", "is_bot": False})
        assert main.GAP_HINT_TEXT not in plugin._activity.render(drain=True)

    asyncio.run(scenario())


# ------------------------------------------------------------------ 连续对话窗口诊断


def test_conversation_window_audits_and_in_window_flags(monkeypatch):
    main = _load_plugin_main()
    plugin = _make_plugin(main, monkeypatch=monkeypatch)

    async def send(player, message):
        await plugin._handle_mc_chat({"player_name": player, "message": message, "is_bot": False})

    def window_records(action=None):
        records = [r for r in plugin.audit.records if r.get("kind") == "mc_chat.window"]
        if action is not None:
            records = [r for r in records if r.get("action") == action]
        return records

    asyncio.run(send("Alice", "mono 你好"))
    opened = window_records("open")
    assert opened and opened[-1]["player"] == "Alice"
    assert opened[-1]["reason"] == "open" and opened[-1]["remaining"] > 0
    assert any(
        r.get("kind") == "mc_chat.enter_llm" and r.get("in_window") is False
        for r in plugin.audit.records
    )
    plugin._end_mc_turn()

    asyncio.run(send("Alice", "帮我砍棵树"))
    assert window_records("renew"), "窗口内续期记审计"
    assert any(
        r.get("kind") == "mc_chat.enter_llm" and r.get("followup") and r.get("in_window") is True
        for r in plugin.audit.records
    )
    plugin._end_mc_turn()

    asyncio.run(send("Bob", "mono 在吗"))
    closes = window_records("close")
    assert any(r["reason"] == "switch" and r["player"] == "Alice" for r in closes)
    plugin._end_mc_turn()

    plugin._mc_chat_window_on_leave("bob")
    closes = window_records("close")
    assert any(r["reason"] == "leave" and r["player"] == "Bob" for r in closes)

    asyncio.run(send("Alice", "mono 你好"))
    plugin._end_mc_turn()
    plugin._mc_chat_window_until = main.time.monotonic() - 1
    asyncio.run(send("Alice", "过期的接话"))
    timeout_closes = [r for r in window_records("close") if r["reason"] == "timeout"]
    assert len(timeout_closes) == 1, "惰性发现的超时只记一次"
    assert any(
        r.get("kind") == "mc_chat.dropped"
        and r.get("reason") == "not_mentioned"
        and r.get("in_window") is False
        for r in plugin.audit.records
    )
    asyncio.run(send("Alice", "再过期的接话"))
    assert len([r for r in window_records("close") if r["reason"] == "timeout"]) == 1

    asyncio.run(send("Alice", "mono 再来"))
    plugin._end_mc_turn()
    plugin.link = None
    asyncio.run(main.MCAgentPlugin.terminate(plugin))
    assert any(
        r.get("kind") == "mc_chat.window"
        and r.get("action") == "close"
        and r.get("reason") == "reload"
        and r.get("player") == "Alice"
        for r in plugin.audit.records
    )

# ------------------------------------------------------------------ 落库、重启恢复与重试


def test_pending_wakes_persist_in_sqlite_and_resume_after_reload(tmp_path, monkeypatch):
    main = _load_plugin_main()
    state = StateStore(tmp_path / "mono-a.sqlite3")
    try:
        plugin = _make_plugin(main, monkeypatch=monkeypatch)
        plugin.state = state
        plugin._begin_mc_turn()
        assert asyncio.run(plugin._wake_task_event_mc({"task_name": "woodcut.gather"}, "事件一")) is True
        assert asyncio.run(plugin._wake_task_event_mc({"task_name": "woodcut.gather"}, "事件二")) is True
        assert asyncio.run(plugin._wake_death_event("mono died")) is True
        assert plugin.events == []
        rows = state.query("SELECT * FROM wake ORDER BY id")
        assert [r["text"] for r in rows] == ["事件一", "事件二", "你刚才死了：mono died。"]
        assert rows[0]["session"] == "mcagent_mc:GroupMessage:node-1"
        assert rows[0]["source"] == "task" and rows[2]["source"] == "death"
        assert rows[0]["created_at"] > 0 and rows[0]["attempts"] == 0
        assert len(plugin._pending_wake_events) == 3

        reloaded = _make_plugin(main, monkeypatch=monkeypatch)
        reloaded.state = state
        reloaded._mc_turn_busy = False
        assert reloaded.events == []
        asyncio.run(main._flush_pending_wakes(reloaded))
        assert len(reloaded.events) == 1, "重载后继续投递并合并成一条"
        assert reloaded.events[0]["text"].splitlines() == ["事件一", "事件二", "你刚才死了：mono died。"]
        assert state.query("SELECT * FROM wake") == []
        reloaded._end_mc_turn()
    finally:
        state.close()


def test_wake_publish_failure_retries_then_succeeds_without_repeating_fallback(tmp_path, monkeypatch):
    main = _load_plugin_main()
    state = StateStore(tmp_path / "mono-a.sqlite3")
    try:
        plugin = _make_plugin(main, monkeypatch=monkeypatch, publish_result=False)
        plugin.state = state

        async def scenario():
            plugin._begin_mc_turn()
            await plugin._wake_task_event_mc(
                {"task_name": "woodcut.gather", "status": "completed"}, "你刚才做的砍树做完了。"
            )
            plugin._mc_turn_busy = False
            await main._flush_pending_wakes(plugin)
            rows = state.query("SELECT * FROM wake")
            assert len(rows) == 1 and rows[0]["attempts"] == 1
            assert rows[0]["retry_at"] > main.time.time() - 1
            assert plugin.skills.said == ["砍树做完了"]
            assert main._has_pending_wakes(plugin) is True

            # 未到重试间隔不重发
            attempts_seen = len(plugin.events)
            await main._flush_pending_wakes(plugin)
            assert len(plugin.events) == attempts_seen
            # 到点后重试成功，不再重复回退
            with state.transaction() as conn:
                conn.execute("UPDATE wake SET retry_at = 0")
            plugin.publish_state["publish_ok"] = True
            await main._flush_pending_wakes(plugin)
            assert len(plugin.events) == attempts_seen + 1
            assert state.query("SELECT * FROM wake") == []
            assert plugin.skills.said == ["砍树做完了"]

        asyncio.run(scenario())
    finally:
        state.close()


def test_wake_undeliverable_for_a_day_is_dropped_and_audited(tmp_path, monkeypatch):
    main = _load_plugin_main()
    state = StateStore(tmp_path / "mono-a.sqlite3")
    try:
        plugin = _make_plugin(main, monkeypatch=monkeypatch, publish_result=False)
        plugin.state = state
        old = main.time.time() - WAKE_GIVE_UP_SECONDS - 5
        main._enqueue_pending_wake(
            plugin,
            {"source": "task", "text": "过期的唤醒", "created_at": old, "retry_at": 0},
        )
        assert len(state.query("SELECT * FROM wake")) == 1
        asyncio.run(main._flush_pending_wakes(plugin))
        assert state.query("SELECT * FROM wake") == []
        assert plugin.events == []
        assert any(
            r.get("kind") == "mc_chat.wake_dropped"
            and r.get("reason") == "undeliverable_for_a_day"
            for r in plugin.audit.records
        )
    finally:
        state.close()
