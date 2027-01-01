"""出站消息合并、限段与限速（纯逻辑 + 平台/QQ 接线）。"""

import asyncio
import importlib.util
import pathlib
import sys
import types

import pytest

from astrbot.api.message_components import Plain
from astrbot.core.message.message_event_result import MessageChain

from mcagent import mc_platform
from mcagent.config import ConfigError, MC_PLATFORM_ID, load_config
from mcagent.outbound import (
    MinIntervalLimiter,
    OutboundCoalescer,
    OutboundConfig,
    merge_segments,
)

ROOT = pathlib.Path(__file__).resolve().parents[1]
_LOADED = {}


def _load_plugin_main():
    if "main" in _LOADED:
        return _LOADED["main"]
    pkg_name = "outbound_coalesce_test_pkg"
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(ROOT)]
    sys.modules[pkg_name] = pkg
    spec = importlib.util.spec_from_file_location(f"{pkg_name}.main", ROOT / "main.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"{pkg_name}.main"] = mod
    spec.loader.exec_module(mod)
    _LOADED["main"] = mod
    return mod


# ------------------------------------------------------------------ config


def test_outbound_config_defaults_and_parsing():
    defaults = load_config({}, env={})
    assert defaults.outbound == OutboundConfig(
        enabled=True,
        max_segments_per_turn=1,
        max_chars_per_message=256,
        min_interval_seconds=0.5,
        coalesce_window_seconds=0.5,
    )

    cfg = load_config(
        {
            "outbound": {
                "enabled": False,
                "max_segments_per_turn": 3,
                "max_chars_per_message": 120,
                "min_interval_seconds": 0.2,
                "coalesce_window_seconds": 1.5,
            }
        },
        env={},
    )
    assert cfg.outbound.enabled is False
    assert cfg.outbound.max_segments_per_turn == 3
    assert cfg.outbound.max_chars_per_message == 120
    assert cfg.outbound.min_interval_seconds == 0.2
    assert cfg.outbound.coalesce_window_seconds == 1.5


@pytest.mark.parametrize(
    "raw",
    [
        {"max_segments_per_turn": 0},
        {"max_segments_per_turn": 6},
        {"max_chars_per_message": 15},
        {"max_chars_per_message": 2001},
        {"min_interval_seconds": -1},
        {"min_interval_seconds": 61},
        {"coalesce_window_seconds": -1},
        {"coalesce_window_seconds": 31},
    ],
)
def test_outbound_config_rejects_out_of_range(raw):
    with pytest.raises(ConfigError):
        load_config({"outbound": raw}, env={})


# ------------------------------------------------------------------ pure merge


def test_merge_segments_merges_into_one_segment():
    assert merge_segments(["第一句。", "第二句。", "  "], max_segments=1, max_chars=256) == [
        "第一句。\n第二句。"
    ]
    assert merge_segments([], max_segments=1, max_chars=256) == []


def test_merge_segments_truncates_over_char_limit():
    assert merge_segments(["abcdefghij"], max_segments=1, max_chars=4) == ["abcd"]


def test_merge_segments_splits_and_caps_segment_count():
    assert merge_segments(["abcdefghij"], max_segments=2, max_chars=4) == ["abcd", "efgh"]


# ------------------------------------------------------------------ limiter


def test_min_interval_limiter_spaces_sends():
    now = [0.0]
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)
        now[0] += seconds

    limiter = MinIntervalLimiter(1.0, clock=lambda: now[0], sleep=fake_sleep)

    async def scenario():
        await limiter.wait()
        await limiter.wait()
        await limiter.wait()

    asyncio.run(scenario())
    assert slept == [1.0, 1.0]


def test_coalescer_merges_limits_turn_and_rate_limits():
    now = [0.0]
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)
        now[0] += seconds

    cfg = OutboundConfig(
        enabled=True,
        max_segments_per_turn=2,
        max_chars_per_message=100,
        min_interval_seconds=1.0,
        coalesce_window_seconds=0.5,
    )
    coalescer = OutboundCoalescer(cfg, clock=lambda: now[0], sleep=fake_sleep)
    sent = []

    async def send(text):
        sent.append(text)

    async def scenario():
        coalescer.add("k", "第一段")
        coalescer.add("k", "第二段")
        await coalescer.flush("k", send)
        coalescer.add("k", "第三段")
        await coalescer.flush("k", send)
        coalescer.add("k", "第四段")
        await coalescer.flush("k", send)  # 超过每回合 2 段上限，丢弃
        coalescer.reset_turn("k")
        coalescer.add("k", "第五段")
        await coalescer.flush("k", send)

    asyncio.run(scenario())
    assert sent == ["第一段\n第二段", "第三段", "第五段"]
    assert slept == [1.0, 1.0]


def test_coalescer_disabled_passes_through_without_truncation_or_delay():
    cfg = OutboundConfig(enabled=False, max_segments_per_turn=1, max_chars_per_message=4)
    coalescer = OutboundCoalescer(cfg)
    sent = []

    async def send(text):
        sent.append(text)

    async def scenario():
        await coalescer.send_text("abcdef", send)
        await coalescer.send_text("  ", send)

    asyncio.run(scenario())
    assert sent == ["abcdef"]


def test_coalescer_enabled_send_text_truncates_and_limits():
    cfg = OutboundConfig(
        enabled=True,
        max_segments_per_turn=1,
        max_chars_per_message=4,
        min_interval_seconds=0.0,
    )
    coalescer = OutboundCoalescer(cfg)
    sent = []

    async def send(text):
        sent.append(text)

    asyncio.run(coalescer.send_text("abcdef", send))
    assert sent == ["abcd"]


# ------------------------------------------------------------------ platform wiring


def _make_platform():
    queue = asyncio.Queue()
    platform = mc_platform.MCChatPlatform({"id": MC_PLATFORM_ID}, {}, queue)
    return platform


def test_platform_merges_segments_within_turn():
    platform = _make_platform()
    sent = []

    async def sender(text):
        sent.append(text)

    platform.set_sender(sender)
    platform.set_outbound_config(
        OutboundConfig(
            enabled=True,
            max_segments_per_turn=1,
            max_chars_per_message=256,
            min_interval_seconds=0.0,
            coalesce_window_seconds=0.05,
        )
    )

    async def scenario():
        platform.begin_turn()
        await platform.deliver("node-1", MessageChain([Plain("第一段。")]))
        await platform.deliver("node-1", MessageChain([Plain("第二段。")]))
        await platform.deliver("node-1", MessageChain([Plain("第三段。")]))
        assert sent == []
        await platform.flush_turn()
        platform.end_turn()

    try:
        asyncio.run(scenario())
        assert sent == ["第一段。\n第二段。\n第三段。"]
    finally:
        asyncio.run(platform.terminate())
        mc_platform.reset_mc_platform_state()


def test_platform_disabled_passes_through_immediately():
    platform = _make_platform()
    sent = []

    async def sender(text):
        sent.append(text)

    platform.set_sender(sender)
    platform.set_outbound_config(OutboundConfig(enabled=False))

    async def scenario():
        platform.begin_turn()
        await platform.deliver("node-1", MessageChain([Plain("第一段")]))
        await platform.deliver("node-1", MessageChain([Plain("第二段")]))
        platform.end_turn()

    try:
        asyncio.run(scenario())
        assert sent == ["第一段", "第二段"]
    finally:
        asyncio.run(platform.terminate())
        mc_platform.reset_mc_platform_state()


def test_platform_window_flushes_when_no_turn_active():
    platform = _make_platform()
    sent = []

    async def sender(text):
        sent.append(text)

    platform.set_sender(sender)
    platform.set_outbound_config(
        OutboundConfig(
            enabled=True,
            max_segments_per_turn=1,
            max_chars_per_message=256,
            min_interval_seconds=0.0,
            coalesce_window_seconds=0.02,
        )
    )

    async def scenario():
        await platform.deliver("node-1", MessageChain([Plain("你好")]))
        assert sent == []
        await asyncio.sleep(0.08)

    try:
        asyncio.run(scenario())
        assert sent == ["你好"]
    finally:
        asyncio.run(platform.terminate())
        mc_platform.reset_mc_platform_state()


# ------------------------------------------------------------------ QQ / ops wiring


class _FakeContext:
    def __init__(self):
        self.sent = []

    async def send_message(self, umo, chain):
        self.sent.append((umo, "".join(comp.text for comp in chain.chain if isinstance(comp, Plain))))


def test_qq_sender_uses_outbound_policy_and_passthrough_when_disabled():
    main = _load_plugin_main()

    class FakePlugin:
        def __init__(self, outbound):
            self.context = _FakeContext()
            self._outbound_qq = outbound

    enabled_plugin = FakePlugin(
        OutboundCoalescer(
            OutboundConfig(
                enabled=True,
                max_segments_per_turn=1,
                max_chars_per_message=4,
                min_interval_seconds=0.0,
            )
        )
    )
    asyncio.run(main.MCAgentPlugin._send_qq_text(enabled_plugin, "umo", "abcdef"))
    assert enabled_plugin.context.sent == [("umo", "abcd")]

    disabled_plugin = FakePlugin(
        OutboundCoalescer(OutboundConfig(enabled=False, max_chars_per_message=4))
    )
    asyncio.run(main.MCAgentPlugin._send_qq_text(disabled_plugin, "umo", "abcdef"))
    assert disabled_plugin.context.sent == [("umo", "abcdef")]


def test_ops_replies_merge_only_when_enabled_and_multiple():
    main = _load_plugin_main()
    plugin = types.SimpleNamespace(cfg=load_config({}, env={}))
    assert main.MCAgentPlugin._outbound_reply_segments(plugin, ["a", "b"]) == ["a\nb"]
    assert main.MCAgentPlugin._outbound_reply_segments(plugin, ["a"]) == ["a"]

    plugin.cfg = load_config({"outbound": {"enabled": False}}, env={})
    assert main.MCAgentPlugin._outbound_reply_segments(plugin, ["a", "b"]) == ["a", "b"]
