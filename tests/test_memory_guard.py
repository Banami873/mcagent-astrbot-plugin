import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from mcagent.config import Config, ConfigError, MemoryGuardConfig, load_config, validate_config
from mcagent.conversation import KIND_MC_PUBLIC
from mcagent.hooks import LIVINGMEMORY_PLUGIN_ID, LivingMemoryMemoryHook
from tests.conftest import make_raw
from tests.test_hooks import FakeContext, FakeEngine, livingmemory_plugin, star


def guard_cfg(**guard):
    raw = make_raw(
        bridge={"mapping": [], "ops_group_id": "group-1"},
        memory_guard=guard,
    )
    return load_config(raw, env={})


def experience(server_id="srv", actor="Alex", text="晚上去松林站", event_key="k"):
    return SimpleNamespace(
        event_key=event_key,
        kind=KIND_MC_PUBLIC,
        server_id=server_id,
        session_id="sess",
        actor=actor,
        text=text,
        timestamp=1.0,
    )


def make_hook(cfg):
    engine = FakeEngine()
    ctx = FakeContext([star(LIVINGMEMORY_PLUGIN_ID, livingmemory_plugin(engine))])
    return LivingMemoryMemoryHook(cfg, lambda: ctx), engine


async def test_isolated_server_is_skipped_without_writing():
    cfg = guard_cfg(isolated_server_ids=["test"])
    hook, engine = make_hook(cfg)
    assert await hook(experience(server_id="test")) is False
    assert engine.calls == []


async def test_test_account_is_skipped_without_writing():
    cfg = guard_cfg(test_accounts=["TestBot"])
    hook, engine = make_hook(cfg)
    assert await hook(experience(actor="testbot")) is False
    assert engine.calls == []


async def test_blocked_word_is_skipped_without_writing():
    cfg = guard_cfg(blocked_words=["接口", "backend"])
    hook, engine = make_hook(cfg)
    assert await hook(experience(text="查一下接口")) is False
    assert await hook(experience(text="Backend 挂了")) is False
    assert engine.calls == []


async def test_normal_experience_is_written_when_guard_configured():
    cfg = guard_cfg(
        isolated_server_ids=["test"],
        test_accounts=["TestBot"],
        blocked_words=["接口"],
    )
    hook, engine = make_hook(cfg)
    assert await hook(experience()) is True
    assert len(engine.calls) == 1
    assert engine.calls[0][0] == "[MC公屏·srv] Alex：晚上去松林站"


async def test_missing_memory_guard_config_allows_by_default():
    cfg = load_config(
        make_raw(bridge={"mapping": [], "ops_group_id": "group-1"}), env={}
    )
    assert cfg.memory_guard.isolated_server_ids == []
    assert cfg.memory_guard.test_accounts == []
    assert cfg.memory_guard.blocked_words == []
    hook, engine = make_hook(cfg)
    assert await hook(experience()) is True
    assert len(engine.calls) == 1


def test_schema_defaults_load_and_validation_rejects_blank_items():
    schema_path = Path(__file__).resolve().parents[1] / "_conf_schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    defaults = {
        key: spec.get("default")
        for key, spec in schema["memory_guard"]["items"].items()
    }
    cfg = load_config(make_raw(memory_guard=defaults), env={})
    assert cfg.memory_guard.blocked_words == defaults["blocked_words"]
    assert cfg.memory_guard.blocked_words  # schema 提供默认词表
    bad = Config(memory_guard=MemoryGuardConfig(blocked_words=["  "]))
    with pytest.raises(ConfigError, match="memory_guard.blocked_words"):
        validate_config(bad)
