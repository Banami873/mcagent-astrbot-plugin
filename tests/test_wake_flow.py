"""Focused tests for the deterministic QQ wake handler in plugin main.py.

Loads ``main.py`` as a submodule of a synthetic package so relative imports
work without a running AstrBot instance; only the wake handler, filter and
``on_llm_request`` injection are exercised with fakes.
"""

import asyncio
import importlib.util
import pathlib
import sys
import types
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[1]
_LOADED = {}


def _load_plugin_main():
    if "main" in _LOADED:
        return _LOADED["main"]
    pkg_name = "wake_test_plugin_pkg"
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(ROOT)]
    sys.modules[pkg_name] = pkg
    spec = importlib.util.spec_from_file_location(f"{pkg_name}.main", ROOT / "main.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"{pkg_name}.main"] = mod
    spec.loader.exec_module(mod)
    _LOADED["main"] = mod
    return mod


class FakeEvent:
    def __init__(self, adapter_id="llm-1", wake=True):
        self.adapter_id = adapter_id
        self.private = True
        self.is_at_or_wake_command = wake
        self.extras = {}
        self.stopped = False

    def get_platform_id(self):
        return self.adapter_id

    def is_private_chat(self):
        return self.private

    def get_sender_id(self):
        return "llm-openid-alice"

    def get_sender_name(self):
        return "Alice"

    def get_group_id(self):
        return ""

    @property
    def unified_msg_origin(self):
        return "aiocqhttp:FriendMessage:llm-1"

    def set_extra(self, key, value):
        self.extras[key] = value

    def get_extra(self, key=None, default=None):
        if key is None:
            return self.extras
        return self.extras.get(key, default)


class FakeSkills:
    def __init__(self, status):
        self.status = status
        self.wake_result = {
            "ok": True, "already_online": False, "state": "connected", "message": "已重新上线并连接成功",
        }
        self.calls = []

    async def probe_status(self, timeout=1.0):
        self.calls.append(("probe_status", timeout))
        return self.status

    async def come_online(self, *, requester="", wait_seconds=None):
        self.calls.append(("come_online", requester))
        return dict(self.wake_result)


def _fake_plugin(skills, *, is_llm=True):
    plugin = SimpleNamespace()
    plugin.cfg = SimpleNamespace(owner_name="", features=SimpleNamespace(approval=True, tools=True))
    plugin.router = SimpleNamespace(is_llm=lambda adapter_id: is_llm)
    plugin.identity = object()
    plugin.skills = skills
    plugin.conversation = None
    plugin._resolve_actor = lambda event: SimpleNamespace(user_id="u-alice", name="Alice", role="member")
    return plugin


MANUAL_EXIT = {"state": "quit", "manual_exit": True, "connected": False, "self": None}


def test_wake_filter_matches_only_llm_adapter_waking_messages():
    main = _load_plugin_main()
    main._LLM_ADAPTER_IDS.clear()
    main._LLM_ADAPTER_IDS.add("llm-1")
    try:
        wake_filter = main.CharacterWakeFilter()
        event = FakeEvent()
        assert wake_filter.filter(event, None) is True
        event.is_at_or_wake_command = False
        assert wake_filter.filter(event, None) is False, "普通群消息不得触发叫醒"
        event.is_at_or_wake_command = True
        event.adapter_id = "ops-1"
        assert wake_filter.filter(event, None) is False, "非 LLM 适配器不得触发叫醒"
    finally:
        main._LLM_ADAPTER_IDS.clear()


def test_wake_handler_reconnects_offline_character_without_stopping_message():
    main = _load_plugin_main()
    skills = FakeSkills(dict(MANUAL_EXIT))
    plugin = _fake_plugin(skills)
    event = FakeEvent()
    asyncio.run(main.MCAgentPlugin.on_character_wake(plugin, event))
    assert skills.calls == [("probe_status", 1.0), ("come_online", "u-alice")]
    assert event.extras["mcagent_wake"]["ok"] is True
    assert event.stopped is False, "叫醒不得拦截本轮 QQ 消息"


def test_wake_handler_is_noop_when_online_or_probe_unavailable():
    main = _load_plugin_main()
    for status in (
        {"state": "connected", "connected": True, "manual_exit": False, "self": None},
        {"state": "disconnected", "self": None, "disconnect_reason": "end:x"},
        None,
    ):
        skills = FakeSkills(status)
        plugin = _fake_plugin(skills)
        event = FakeEvent()
        asyncio.run(main.MCAgentPlugin.on_character_wake(plugin, event))
        assert skills.calls == [("probe_status", 1.0)]
        assert "mcagent_wake" not in event.extras


def test_wake_handler_skips_non_llm_adapter_or_disabled_skills():
    main = _load_plugin_main()
    skills = FakeSkills(dict(MANUAL_EXIT))
    event = FakeEvent()
    asyncio.run(main.MCAgentPlugin.on_character_wake(_fake_plugin(skills, is_llm=False), event))
    assert skills.calls == []

    disabled = _fake_plugin(skills)
    disabled.skills = None
    asyncio.run(main.MCAgentPlugin.on_character_wake(disabled, event))
    assert skills.calls == []


def test_on_llm_request_injects_wake_success_fact():
    main = _load_plugin_main()
    skills = FakeSkills(dict(MANUAL_EXIT))
    plugin = _fake_plugin(skills)
    event = FakeEvent()
    asyncio.run(main.MCAgentPlugin.on_character_wake(plugin, event))

    req = SimpleNamespace(system_prompt="BASE")
    asyncio.run(main.MCAgentPlugin.on_llm_request(plugin, event, req))
    assert req.system_prompt.startswith("BASE")
    assert "离线叫醒" in req.system_prompt
    assert "重新上线" in req.system_prompt and "已连接" in req.system_prompt
    assert "不要说" in req.system_prompt


def test_on_llm_request_injects_wake_failure_fact_truthfully():
    main = _load_plugin_main()
    skills = FakeSkills(dict(MANUAL_EXIT))
    skills.wake_result = {
        "ok": False, "already_online": False, "state": "connecting",
        "message": "已请求上线，但 15 秒内未确认连接（当前连接中）",
    }
    plugin = _fake_plugin(skills)
    event = FakeEvent()
    asyncio.run(main.MCAgentPlugin.on_character_wake(plugin, event))

    req = SimpleNamespace(system_prompt="BASE")
    asyncio.run(main.MCAgentPlugin.on_llm_request(plugin, event, req))
    assert "未成功" in req.system_prompt
    assert "15 秒内未确认连接" in req.system_prompt
    assert "不要谎称" in req.system_prompt


def test_on_llm_request_without_wake_has_no_wake_note():
    main = _load_plugin_main()
    plugin = _fake_plugin(FakeSkills(None))
    req = SimpleNamespace(system_prompt="BASE")
    asyncio.run(main.MCAgentPlugin.on_llm_request(plugin, FakeEvent(), req))
    assert "离线叫醒" not in req.system_prompt
