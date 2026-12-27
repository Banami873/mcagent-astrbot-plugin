"""Focused tests for the MC public-chat entry (mc_chat / mcagent_mc platform)."""

import asyncio
import importlib.util
import pathlib
import sys
import types
from types import SimpleNamespace

import pytest

from astrbot.api.message_components import Plain
from astrbot.core.message.message_event_result import MessageChain

from mcagent.config import ConfigError, MC_PLATFORM_ID, load_config
from mcagent.context import build_llm_context
from mcagent.identity import IdentityService

ROOT = pathlib.Path(__file__).resolve().parents[1]
_LOADED = {}


def _load_plugin_main():
    if "main" in _LOADED:
        return _LOADED["main"]
    pkg_name = "mc_chat_test_plugin_pkg"
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(ROOT)]
    sys.modules[pkg_name] = pkg
    spec = importlib.util.spec_from_file_location(f"{pkg_name}.main", ROOT / "main.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"{pkg_name}.main"] = mod
    spec.loader.exec_module(mod)
    _LOADED["main"] = mod
    return mod


def _cfg(*, bot_names=("mono",), allowed=(), llm=(MC_PLATFORM_ID,), admins=(), window=None):
    mc_chat = {"bot_names": list(bot_names), "allowed_players": list(allowed)}
    if window is not None:
        mc_chat["conversation_window_seconds"] = window
    return load_config(
        {
            "adapters": {"llm": list(llm), "ops": ["ops-1"]},
            "mc_chat": mc_chat,
            "admins": list(admins),
        },
        env={},
    )


# ------------------------------------------------------------------ config


def test_mc_chat_config_parses_lists_and_defaults():
    cfg = load_config(
        {"mc_chat": {"bot_names": "mono, @mono\n小mono", "allowed_players": ["Alice", "Bob"]}},
        env={},
    )
    assert cfg.mc_chat.bot_names == ["mono", "@mono", "小mono"]
    assert cfg.mc_chat.allowed_players == ["Alice", "Bob"]

    defaults = load_config({}, env={})
    assert defaults.mc_chat.bot_names == []
    assert defaults.mc_chat.allowed_players == []
    assert defaults.mc_chat.conversation_window_seconds == 90
    assert load_config({"mc_chat": {"conversation_window_seconds": 0}}, env={}).mc_chat.conversation_window_seconds == 0
    assert load_config({"mc_chat": {"conversation_window_seconds": 3600}}, env={}).mc_chat.conversation_window_seconds == 3600
    for bad in (-1, 3601, "abc"):
        with pytest.raises(ConfigError):
            load_config({"mc_chat": {"conversation_window_seconds": bad}}, env={})


def test_mc_chat_config_rejects_mc_platform_in_ops():
    with pytest.raises(ConfigError):
        load_config(
            {"adapters": {"llm": [MC_PLATFORM_ID], "ops": [MC_PLATFORM_ID]}},
            env={},
        )


# ------------------------------------------------------------------ identity


def test_resolve_mc_chat_admin_member_and_unmapped():
    cfg = _cfg(
        allowed=("Alice", "Bob"),
        admins=[{"name": "Owner", "mc_name": "Steve", "identities": []}],
    )
    identity = IdentityService(cfg)
    admin = identity.resolve_mc_chat(MC_PLATFORM_ID, "steve")
    assert admin.role == "admin"
    assert admin.name == "Owner"
    assert admin.mc_name == "Steve"
    assert admin.mc_names == ("Steve",)

    member = identity.resolve_mc_chat(MC_PLATFORM_ID, "alice")
    assert member.role == "member"
    assert member.mc_name == "alice"

    outsider = identity.resolve_mc_chat(MC_PLATFORM_ID, "Mallory")
    assert outsider.role == "unmapped"


def test_resolve_mc_chat_empty_allowlist_admits_everyone_as_member():
    identity = IdentityService(_cfg(allowed=()))
    actor = identity.resolve_mc_chat(MC_PLATFORM_ID, "AnyPlayer")
    assert actor.role == "member"
    assert actor.mc_names == ("AnyPlayer",)


# ------------------------------------------------------------------ context


def test_mc_chat_context_says_public_mc_not_qq():
    note = build_llm_context(
        is_private=False,
        actor_name="Alice",
        actor_role="member",
        owner_name="Owner",
        embodiment_enabled=True,
        mc_chat=True,
        mc_server="生存服",
    )
    assert "MC 公屏会话" in note and "生存服" in note
    assert "不是 QQ 群聊" in note
    assert "当前 QQ 会话" not in note
    assert "普通玩家" in note
    assert "角色控制已启用" in note

    admin_note = build_llm_context(
        is_private=False,
        actor_name="Owner",
        actor_role="admin",
        owner_name="Owner",
        mc_chat=True,
        mc_server="生存服",
    )
    assert "管理员（与 QQ 管理员同权）" in admin_note


def test_mc_chat_context_marks_followup_event_and_unified_snapshot():
    snapshot = "【统一接地快照（插件自动提供，每轮更新，不是用户说的话）】\n【角色自身】\n- 位置：(1.0, 64.0, 2.0)"
    followup = build_llm_context(
        is_private=False,
        actor_name="Alice",
        actor_role="member",
        owner_name="Owner",
        mc_chat=True,
        mc_chat_followup=True,
        mc_server="生存服",
        snapshot=snapshot,
    )
    assert "接着刚才的对话" in followup and "没有重复叫你的名字" in followup
    assert "仍然是在对你说" in followup
    assert "【统一接地快照" in followup and "位置：(1.0, 64.0, 2.0)" in followup

    event = build_llm_context(
        is_private=False,
        actor_name="事件",
        actor_role="member",
        owner_name="Owner",
        mc_chat=True,
        mc_chat_event="你刚才做的砍树做完了。",
        mc_server="生存服",
        snapshot=snapshot,
    )
    assert "不是玩家发来的消息" in event and "系统事件" in event
    assert "你刚才做的砍树做完了。" in event
    assert "点名你说话" not in event
    assert "【统一接地快照" in event

    plain = build_llm_context(
        is_private=False,
        group_id="g1",
        actor_name="Alice",
        actor_role="member",
        snapshot=snapshot,
    )
    assert "【统一接地快照" in plain and "你的角色现在" not in plain


# ------------------------------------------------------------------ plugin entry filter


class FakeSkills:
    def __init__(self, status, wake_result=None):
        self.status = status
        self.wake_result = wake_result or {
            "ok": True,
            "already_online": False,
            "state": "connected",
            "message": "已重新上线并连接成功",
        }
        self.calls = []

    async def probe_status(self, timeout=1.0):
        self.calls.append(("probe_status", timeout))
        return self.status

    async def come_online(self, *, requester="", wait_seconds=None):
        self.calls.append(("come_online", requester))
        return dict(self.wake_result)

    async def say(self, text):
        self.calls.append(("say", text))
        return "已在游戏内发言"


class FakeBridge:
    def __init__(self):
        self.chats = []

    async def on_mc_chat(self, data):
        self.chats.append(data)


class FakeConversation:
    def __init__(self):
        self.events = []

    async def ingest(self, event):
        self.events.append(event)
        return SimpleNamespace(
            accepted=False, reason="", output_target="", experience=False, participation="", memory=""
        )


class FakeAudit:
    def __init__(self):
        self.records = []

    def write(self, record):
        self.records.append(record)


class FakeLink:
    def __init__(self, node_id="node-1", server_name="测试服"):
        self.session = SimpleNamespace(node_id=node_id, server_name=server_name)


CONNECTED = {"state": "connected", "connected": True, "manual_exit": False}
MANUAL_EXIT = {"state": "quit", "connected": False, "manual_exit": True}
DISCONNECTED = {"state": "disconnected", "connected": False, "manual_exit": False}


def _fake_plugin(main, *, skills, cfg=None, published=None, platform=True, monkeypatch):
    plugin = SimpleNamespace()
    plugin.cfg = cfg or _cfg()
    plugin.identity = IdentityService(plugin.cfg)
    plugin.skills = skills
    plugin.link = FakeLink()
    plugin.bridge = FakeBridge()
    plugin.conversation = FakeConversation()
    plugin.audit = FakeAudit()
    plugin._mc_chat_warned = set()
    plugin._mc_chat_window_player = ""
    plugin._mc_chat_window_until = 0.0
    plugin._mc_turn_busy = False
    plugin._mc_turn_started = 0.0
    plugin._mc_turn_idle = asyncio.Event()
    plugin._mc_turn_idle.set()
    plugin._mc_turn_release_task = None
    plugin._tasks = set()
    for name in (
        "_warn_mc_chat_once",
        "_mc_chat_admitted",
        "_mc_chat_mentions",
        "_mc_chat_window_seconds",
        "_mc_chat_window_on_leave",
        "_handle_mc_chat",
        "_enter_mc_chat_llm",
        "_deliver_mc_chat",
        "_publish_task_notification_mc",
        "_wake_task_event_mc",
        "_mc_turn_active",
        "_cancel_mc_turn_release",
        "_begin_mc_turn",
        "_end_mc_turn",
        "_schedule_mc_turn_release",
        "_spawn",
        "_publish_mc_chat_when_idle",
    ):
        setattr(plugin, name, types.MethodType(getattr(main.MCAgentPlugin, name), plugin))
    if published is not None:
        monkeypatch.setattr(
            main.mc_platform, "current_mc_platform", lambda: object() if platform else None
        )
        monkeypatch.setattr(
            main.mc_platform, "publish_mc_chat", lambda **kwargs: published.append(kwargs) or True
        )
    return plugin


def test_unlisted_player_message_is_dropped_before_bridge_and_memory(monkeypatch):
    main = _load_plugin_main()
    published = []
    plugin = _fake_plugin(
        main, skills=FakeSkills(CONNECTED), cfg=_cfg(allowed=("Alice",)), published=published,
        monkeypatch=monkeypatch,
    )
    asyncio.run(
        plugin._handle_mc_chat({"player_name": "Mallory", "message": "mono 你好", "is_bot": False})
    )
    assert plugin.bridge.chats == []
    assert plugin.conversation.events == []
    assert published == []
    assert any(r.get("kind") == "mc_chat.dropped" for r in plugin.audit.records)


def test_admitted_message_without_mention_keeps_bridge_and_memory_only(monkeypatch):
    main = _load_plugin_main()
    published = []
    plugin = _fake_plugin(main, skills=FakeSkills(CONNECTED), published=published, monkeypatch=monkeypatch)
    asyncio.run(plugin._handle_mc_chat({"player_name": "Alice", "message": "今天天气不错", "is_bot": False}))
    assert len(plugin.bridge.chats) == 1
    assert len(plugin.conversation.events) == 1
    assert published == []
    assert plugin.skills.calls == []


def test_mentioned_message_publishes_when_character_connected(monkeypatch):
    main = _load_plugin_main()
    published = []
    plugin = _fake_plugin(main, skills=FakeSkills(CONNECTED), published=published, monkeypatch=monkeypatch)
    asyncio.run(plugin._handle_mc_chat({"player_name": "Alice", "message": "@MONO 帮我砍树", "is_bot": False}))
    assert len(published) == 1
    assert published[0]["player"] == "Alice"
    assert published[0]["text"] == "@MONO 帮我砍树"
    assert published[0]["server_id"] == "node-1"
    assert published[0]["server_name"] == "测试服"
    assert published[0]["followup"] is False
    assert plugin.skills.calls == [("probe_status", 1.0)]


def test_mentioned_message_waits_for_busy_mc_turn_then_publishes(monkeypatch):
    main = _load_plugin_main()
    published = []
    plugin = _fake_plugin(main, skills=FakeSkills(CONNECTED), published=published, monkeypatch=monkeypatch)

    async def scenario():
        plugin._begin_mc_turn()
        await plugin._handle_mc_chat({"player_name": "Alice", "message": "mono 在吗", "is_bot": False})
        assert published == []
        assert not any(r.get("kind") == "mc_chat.enter_llm" for r in plugin.audit.records)
        plugin._end_mc_turn()
        for _ in range(20):
            if published:
                break
            await asyncio.sleep(0.01)
        assert len(published) == 1
        assert published[0]["text"] == "mono 在吗"
        assert plugin._mc_turn_busy is True
        assert any(r.get("kind") == "mc_chat.enter_llm" and r.get("published") for r in plugin.audit.records)

    asyncio.run(scenario())


def test_task_notification_mc_speaks_via_character_say(monkeypatch):
    main = _load_plugin_main()
    published = []
    plugin = _fake_plugin(main, skills=FakeSkills(CONNECTED), published=published, monkeypatch=monkeypatch)
    ok = asyncio.run(
        plugin._publish_task_notification_mc(
            server_id="node-1", server_name="测试服", player="Mono_official",
            text="woodcut.gather已完成（任务 t1）",
        )
    )
    assert ok is True
    assert published == [], "通知不能注入成入站消息"
    assert plugin.skills.calls == [("say", "woodcut.gather已完成（任务 t1）")]


def test_mentioned_message_wakes_manual_exit_then_publishes(monkeypatch):
    main = _load_plugin_main()
    published = []
    plugin = _fake_plugin(main, skills=FakeSkills(MANUAL_EXIT), published=published, monkeypatch=monkeypatch)
    asyncio.run(plugin._handle_mc_chat({"player_name": "Alice", "message": "mono 在吗", "is_bot": False}))
    assert plugin.skills.calls == [("probe_status", 1.0), ("come_online", "Alice")]
    assert len(published) == 1
    assert any(r.get("kind") == "mc_chat.enter_llm" and r.get("woke") for r in plugin.audit.records)


def test_mentioned_message_wake_failure_does_not_publish(monkeypatch):
    main = _load_plugin_main()
    published = []
    skills = FakeSkills(MANUAL_EXIT, wake_result={"ok": False, "message": "15 秒内未确认连接"})
    plugin = _fake_plugin(main, skills=skills, published=published, monkeypatch=monkeypatch)
    asyncio.run(plugin._handle_mc_chat({"player_name": "Alice", "message": "mono 在吗", "is_bot": False}))
    assert published == []
    assert any(r.get("kind") == "mc_chat.wake_failed" for r in plugin.audit.records)


def test_mentioned_message_dropped_on_accidental_disconnect(monkeypatch):
    main = _load_plugin_main()
    published = []
    plugin = _fake_plugin(main, skills=FakeSkills(DISCONNECTED), published=published, monkeypatch=monkeypatch)
    asyncio.run(plugin._handle_mc_chat({"player_name": "Alice", "message": "mono 在吗", "is_bot": False}))
    assert published == []
    assert plugin.skills.calls == [("probe_status", 1.0)]


def test_empty_bot_names_closes_entry_but_keeps_bridge_and_memory(monkeypatch):
    main = _load_plugin_main()
    published = []
    plugin = _fake_plugin(
        main, skills=FakeSkills(CONNECTED), cfg=_cfg(bot_names=()), published=published,
        monkeypatch=monkeypatch,
    )
    asyncio.run(plugin._handle_mc_chat({"player_name": "Alice", "message": "mono 在吗", "is_bot": False}))
    assert len(plugin.bridge.chats) == 1
    assert len(plugin.conversation.events) == 1
    assert published == []
    assert plugin.skills.calls == []


def test_bot_own_message_never_enters_model(monkeypatch):
    main = _load_plugin_main()
    published = []
    plugin = _fake_plugin(main, skills=FakeSkills(CONNECTED), published=published, monkeypatch=monkeypatch)
    asyncio.run(plugin._handle_mc_chat({"player_name": "mono", "message": "我是 mono", "is_bot": True}))
    assert published == []
    assert plugin.skills.calls == []


def test_missing_platform_or_llm_adapter_warns_once_and_does_not_publish(monkeypatch):
    main = _load_plugin_main()
    published = []
    plugin = _fake_plugin(main, skills=FakeSkills(CONNECTED), published=published, platform=False, monkeypatch=monkeypatch)
    warnings = []
    monkeypatch.setattr(main.logger, "warning", lambda message: warnings.append(message))
    for _ in range(2):
        asyncio.run(plugin._handle_mc_chat({"player_name": "Alice", "message": "mono 在吗", "is_bot": False}))
    assert published == []
    assert sum("platform_missing" in w or MC_PLATFORM_ID in w for w in warnings) == 1

    cfg = _cfg(llm=("other-llm",))
    plugin2 = _fake_plugin(main, skills=FakeSkills(CONNECTED), cfg=cfg, published=published, monkeypatch=monkeypatch)
    warnings2 = []
    monkeypatch.setattr(main.logger, "warning", lambda message: warnings2.append(message))
    asyncio.run(plugin2._handle_mc_chat({"player_name": "Alice", "message": "mono 在吗", "is_bot": False}))
    assert published == []
    assert any("adapters.llm" in w for w in warnings2)


# ------------------------------------------------------------------ platform adapter


def _make_platform(main, queue=None):
    queue = queue if queue is not None else asyncio.Queue()
    platform = main.mc_platform.MCChatPlatform({"id": MC_PLATFORM_ID}, {}, queue)
    return platform, queue


def test_platform_registered_and_publishes_group_event():
    main = _load_plugin_main()
    from astrbot.core.platform.register import platform_cls_map

    assert MC_PLATFORM_ID in platform_cls_map
    platform, queue = _make_platform(main)
    try:
        assert main.mc_platform.current_mc_platform() is platform
        ok = platform.publish(server_id="node:1", server_name="测试服", player="Alice", text="mono 你好")
        assert ok is True
        event = queue.get_nowait()
        assert event.get_platform_id() == MC_PLATFORM_ID
        assert event.get_sender_id() == "Alice"
        assert event.get_sender_name() == "Alice"
        assert event.get_message_str() == "mono 你好"
        assert event.get_group_id() == "node_1"
        assert event.is_wake is True
        assert event.is_at_or_wake_command is True
        assert event.get_extra("mcagent_mc_server") == "测试服"
        assert event.is_private_chat() is False
    finally:
        asyncio.run(platform.terminate())
        main.mc_platform.reset_mc_platform_state()


def test_platform_event_send_delivers_plain_text_to_registered_sender():
    main = _load_plugin_main()
    platform, queue = _make_platform(main)
    sent = []

    async def sender(text):
        sent.append(text)

    main.mc_platform.set_mc_chat_sender(sender)
    try:
        platform.publish(server_id="node-1", server_name="测试服", player="Alice", text="mono 你好")
        event = queue.get_nowait()
        asyncio.run(event.send(MessageChain([Plain("我在")])))
        assert sent == ["我在"]
    finally:
        main.mc_platform.reset_mc_platform_state()


def test_platform_deliver_ignores_empty_text_and_missing_sender():
    main = _load_plugin_main()
    platform, _ = _make_platform(main)
    try:
        asyncio.run(platform.deliver("node-1", MessageChain([Plain("   ")])))
        asyncio.run(platform.deliver("node-1", MessageChain([Plain("hello")])))
    finally:
        asyncio.run(platform.terminate())
        main.mc_platform.reset_mc_platform_state()


def test_attach_existing_platform_rebinds_instance_after_hot_reload():
    main = _load_plugin_main()
    platform, queue = _make_platform(main)
    sent = []

    async def sender(text):
        sent.append(text)

    try:
        main.mc_platform._platform = None
        manager = SimpleNamespace(
            platform_insts=[SimpleNamespace(meta=lambda: SimpleNamespace(name="other")), platform]
        )
        assert main.mc_platform.current_mc_platform() is None
        assert main.mc_platform.attach_existing_platform(manager) is True
        assert main.mc_platform.current_mc_platform() is platform
        main.mc_platform.set_mc_chat_sender(sender)
        main.mc_platform._sender = None
        assert main.mc_platform.publish_mc_chat(
            server_id="node-1", server_name="测试服", player="Alice", text="mono 你好"
        ) is True
        event = queue.get_nowait()
        asyncio.run(event.send(MessageChain([Plain("我在")])))
        assert sent == ["我在"]
    finally:
        asyncio.run(platform.terminate())
        main.mc_platform.reset_mc_platform_state()


def test_attach_existing_platform_returns_false_without_instance():
    main = _load_plugin_main()
    main.mc_platform.reset_mc_platform_state()
    assert main.mc_platform.attach_existing_platform(SimpleNamespace(platform_insts=[])) is False
    assert main.mc_platform.attach_existing_platform(None) is False
    assert main.mc_platform.current_mc_platform() is None


def test_on_llm_request_injects_mc_chat_context():
    main = _load_plugin_main()
    plugin = SimpleNamespace()
    plugin.cfg = SimpleNamespace(
        owner_name="Owner",
        features=SimpleNamespace(approval=True, tools=True),
    )
    plugin.router = SimpleNamespace(is_llm=lambda adapter_id: adapter_id == MC_PLATFORM_ID)
    plugin.identity = IdentityService(_cfg())
    plugin.skills = object()
    plugin.conversation = None
    plugin.audit = None
    plugin._resolve_actor = types.MethodType(main.MCAgentPlugin._resolve_actor, plugin)

    class FakeMcEvent:
        def get_platform_id(self):
            return MC_PLATFORM_ID

        def get_sender_id(self):
            return "Alice"

        def get_sender_name(self):
            return "Alice"

        def is_private_chat(self):
            return False

        def get_group_id(self):
            return "node-1"

        def get_extra(self, key=None, default=None):
            if key == "mcagent_mc_server":
                return "测试服"
            if key is None:
                return {}
            return default

    req = SimpleNamespace(system_prompt="BASE")
    asyncio.run(main.MCAgentPlugin.on_llm_request(plugin, FakeMcEvent(), req))
    assert "MC 公屏会话" in req.system_prompt and "测试服" in req.system_prompt
    assert "当前 QQ 会话" not in req.system_prompt


def test_wake_handler_skips_mc_platform():
    main = _load_plugin_main()
    skills = FakeSkills(MANUAL_EXIT)
    plugin = SimpleNamespace(
        cfg=SimpleNamespace(),
        router=SimpleNamespace(is_llm=lambda adapter_id: True),
        skills=skills,
    )

    class FakeMcEvent:
        def get_platform_id(self):
            return MC_PLATFORM_ID

    asyncio.run(main.MCAgentPlugin.on_character_wake(plugin, FakeMcEvent()))
    assert skills.calls == []


def test_on_llm_request_injects_caller_and_character_positions_in_mc_chat():
    main = _load_plugin_main()
    plugin = SimpleNamespace()
    plugin.cfg = SimpleNamespace(
        owner_name="Owner",
        features=SimpleNamespace(approval=True, tools=True),
        link=SimpleNamespace(request_timeout_seconds=2.0),
    )
    plugin.router = SimpleNamespace(is_llm=lambda adapter_id: adapter_id == MC_PLATFORM_ID)
    plugin.identity = IdentityService(_cfg())
    plugin.skills = SimpleNamespace(
        probe_status=lambda timeout=1.0: asyncio.sleep(0, result={
            "state": "connected",
            "self": {"x": 1.0, "y": 65.0, "z": 2.0},
        })
    )

    class FakeLink:
        def is_connected(self):
            return True

        async def request(self, method, params=None, timeout=5.0):
            assert method == "player.get" and params == {"player": "Alice"}
            return {"name": "Alice", "position": {"x": 10.0, "y": 64.0, "z": 20.0}}

    plugin.link = FakeLink()
    plugin.conversation = None
    plugin.audit = None
    plugin._resolve_actor = types.MethodType(main.MCAgentPlugin._resolve_actor, plugin)

    class FakeMcEvent:
        def get_platform_id(self):
            return MC_PLATFORM_ID

        def get_sender_id(self):
            return "Alice"

        def get_sender_name(self):
            return "Alice"

        def is_private_chat(self):
            return False

        def get_group_id(self):
            return "node-1"

        def get_extra(self, key=None, default=None):
            if key == "mcagent_mc_server":
                return "测试服"
            if key is None:
                return {}
            return default

    req = SimpleNamespace(system_prompt="BASE")
    asyncio.run(main.MCAgentPlugin.on_llm_request(plugin, FakeMcEvent(), req))
    assert "Alice 在游戏中的位置：(10.00, 64.00, 20.00)" in req.system_prompt
    assert "【统一接地快照" in req.system_prompt
    assert "位置：(1.0, 65.0, 2.0)" in req.system_prompt
    assert "你的角色当前在游戏中的位置" not in req.system_prompt


# ------------------------------------------------------------------ conversation window


def test_followup_within_window_publishes_without_mention(monkeypatch):
    main = _load_plugin_main()
    published = []
    plugin = _fake_plugin(main, skills=FakeSkills(CONNECTED), published=published, monkeypatch=monkeypatch)
    asyncio.run(plugin._handle_mc_chat({"player_name": "Alice", "message": "mono 你好", "is_bot": False}))
    plugin._end_mc_turn()
    asyncio.run(plugin._handle_mc_chat({"player_name": "Alice", "message": "帮我砍棵树", "is_bot": False}))
    assert len(published) == 2
    assert published[0]["followup"] is False
    assert published[1]["text"] == "帮我砍棵树"
    assert published[1]["followup"] is True
    assert any(r.get("kind") == "mc_chat.enter_llm" and r.get("followup") for r in plugin.audit.records)
    assert plugin._mc_chat_window_player == "Alice"


def test_followup_window_expires_and_other_player_does_not_borrow_it(monkeypatch):
    main = _load_plugin_main()
    published = []
    plugin = _fake_plugin(main, skills=FakeSkills(CONNECTED), published=published, monkeypatch=monkeypatch)
    asyncio.run(plugin._handle_mc_chat({"player_name": "Alice", "message": "mono 你好", "is_bot": False}))
    plugin._end_mc_turn()
    assert len(published) == 1

    asyncio.run(plugin._handle_mc_chat({"player_name": "Bob", "message": "帮我砍棵树", "is_bot": False}))
    assert len(published) == 1, "其他玩家不能借用 Alice 的窗口"

    plugin._mc_chat_window_until = main.time.monotonic() - 1
    asyncio.run(plugin._handle_mc_chat({"player_name": "Alice", "message": "帮我砍棵树", "is_bot": False}))
    assert len(published) == 1, "窗口过期后不带称呼不进入模型"


def test_other_player_mention_takes_over_window(monkeypatch):
    main = _load_plugin_main()
    published = []
    plugin = _fake_plugin(main, skills=FakeSkills(CONNECTED), published=published, monkeypatch=monkeypatch)
    asyncio.run(plugin._handle_mc_chat({"player_name": "Alice", "message": "mono 你好", "is_bot": False}))
    plugin._end_mc_turn()
    asyncio.run(plugin._handle_mc_chat({"player_name": "Bob", "message": "mono 在吗", "is_bot": False}))
    plugin._end_mc_turn()
    assert plugin._mc_chat_window_player == "Bob"
    asyncio.run(plugin._handle_mc_chat({"player_name": "Alice", "message": "接着刚才说", "is_bot": False}))
    assert len(published) == 2


def test_player_leave_ends_window(monkeypatch):
    main = _load_plugin_main()
    published = []
    plugin = _fake_plugin(main, skills=FakeSkills(CONNECTED), published=published, monkeypatch=monkeypatch)
    asyncio.run(plugin._handle_mc_chat({"player_name": "Alice", "message": "mono 你好", "is_bot": False}))
    plugin._end_mc_turn()
    plugin._mc_chat_window_on_leave("alice")
    assert plugin._mc_chat_window_player == "" and plugin._mc_chat_window_until == 0.0
    asyncio.run(plugin._handle_mc_chat({"player_name": "Alice", "message": "接着刚才说", "is_bot": False}))
    assert len(published) == 1


def test_window_zero_disables_followup(monkeypatch):
    main = _load_plugin_main()
    published = []
    plugin = _fake_plugin(
        main, skills=FakeSkills(CONNECTED), cfg=_cfg(window=0), published=published, monkeypatch=monkeypatch,
    )
    asyncio.run(plugin._handle_mc_chat({"player_name": "Alice", "message": "mono 你好", "is_bot": False}))
    plugin._end_mc_turn()
    asyncio.run(plugin._handle_mc_chat({"player_name": "Alice", "message": "帮我砍棵树", "is_bot": False}))
    assert len(published) == 1


# ------------------------------------------------------------------ event wake / platform extras


def test_wake_task_event_mc_publishes_event_and_holds_turn(monkeypatch):
    main = _load_plugin_main()
    published = []
    plugin = _fake_plugin(main, skills=FakeSkills(CONNECTED), published=published, monkeypatch=monkeypatch)
    events = []
    monkeypatch.setattr(
        main.mc_platform,
        "publish_mc_event",
        lambda **kwargs: events.append(kwargs) or True,
    )
    ok = asyncio.run(
        plugin._wake_task_event_mc(
            {"task_name": "woodcut.gather", "status": "completed"}, "你刚才做的砍树做完了。"
        )
    )
    assert ok is True
    assert events == [{
        "server_id": "node-1",
        "server_name": "测试服",
        "text": "你刚才做的砍树做完了。",
    }]
    assert plugin._mc_turn_busy is True
    assert any(r.get("kind") == "mc_chat.event_wake" and r.get("published") for r in plugin.audit.records)
    assert published == [], "事件唤醒不是普通入站消息"
    plugin._end_mc_turn()


def test_wake_task_event_mc_queues_when_busy_and_fails_when_offline(monkeypatch):
    main = _load_plugin_main()
    published = []
    events = []
    monkeypatch.setattr(main.mc_platform, "publish_mc_event", lambda **kwargs: events.append(kwargs) or True)
    plugin = _fake_plugin(main, skills=FakeSkills(CONNECTED), published=published, monkeypatch=monkeypatch)
    plugin._begin_mc_turn()
    assert asyncio.run(plugin._wake_task_event_mc({"task_name": "woodcut.gather"}, "事件")) is True
    assert events == [], "会话忙时不立即发布，先排队"
    assert [item["text"] for item in plugin._pending_wake_events] == ["事件"]
    plugin._end_mc_turn()

    offline = _fake_plugin(
        main, skills=FakeSkills(DISCONNECTED), published=published, monkeypatch=monkeypatch,
    )
    assert asyncio.run(offline._wake_task_event_mc({"task_name": "woodcut.gather"}, "事件")) is False
    assert events == []


def test_task_origin_marks_event_wake_as_mc_event():
    main = _load_plugin_main()

    class Event:
        def __init__(self, extra):
            self.extra = extra

        def get_platform_id(self):
            return MC_PLATFORM_ID

        def get_extra(self, key=None, default=None):
            return self.extra.get(key, default)

        unified_msg_origin = "mcagent_mc:GroupMessage:node-1"

    assert main.MCAgentPlugin._task_origin(Event({})) == ("mc", "")
    assert main.MCAgentPlugin._task_origin(Event({"mcagent_event_wake": True})) == ("mc_event", "")


def test_platform_publish_event_and_followup_extras():
    main = _load_plugin_main()
    platform, queue = _make_platform(main)
    try:
        assert platform.publish(
            server_id="node-1", server_name="测试服", player="Alice", text="接着刚才说", followup=True
        ) is True
        event = queue.get_nowait()
        assert event.get_extra("mcagent_mc_followup") is True
        assert event.get_extra("mcagent_mc_event") is None

        assert platform.publish_event(
            server_id="node-1", server_name="测试服", text="你刚才做的砍树做完了。"
        ) is True
        event2 = queue.get_nowait()
        assert event2.get_sender_name() == "事件"
        assert event2.get_message_str() == "你刚才做的砍树做完了。"
        assert event2.get_extra("mcagent_mc_event") == "你刚才做的砍树做完了。"
        assert event2.get_extra("mcagent_event_wake") is True
        assert event2.is_wake is True
        assert platform.publish_event(server_id="node-1", server_name="测试服", text="  ") is False
    finally:
        asyncio.run(platform.terminate())
        main.mc_platform.reset_mc_platform_state()
