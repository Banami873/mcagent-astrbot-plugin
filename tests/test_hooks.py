from types import SimpleNamespace

import pytest

from mcagent.config import load_config
from mcagent.conversation import (
    KIND_MC_PUBLIC,
    ConversationEvent,
    ConversationService,
    HookUnavailable,
)
from mcagent.hooks import (
    COMPANION_PLUGIN_ID,
    LIVINGMEMORY_PLUGIN_ID,
    CompanionParticipationHook,
    LivingMemoryMemoryHook,
    bridge_group_origin,
    find_activated_plugin,
    format_experience_text,
    resolve_default_persona_id,
)
from mcagent.identity import IdentityService
from mcagent.state import StateStore
from tests.conftest import make_raw


def cfg_with(group_id="group-1", features=None):
    raw = make_raw(
        bridge={"mapping": [], "ops_group_id": group_id},
        features=features or {},
    )
    return load_config(raw, env={})


def astrbot_cfg(persona_id="Mono"):
    return {
        "agent": {"config": {"persona": {"persona_id": persona_id}}},
        "provider_settings": {},
    }


class FakeEngine:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    async def add_memory(self, content, **kwargs):
        if self.fail:
            raise RuntimeError("embedding offline")
        self.calls.append((content, kwargs))
        return len(self.calls)


class FakeContext:
    def __init__(self, stars=None, config=None):
        self.stars = list(stars or [])
        self.config = config if config is not None else astrbot_cfg()

    def get_all_stars(self):
        return self.stars

    def get_config(self, umo=None):
        return self.config


def star(plugin_id, instance, activated=True, **extra):
    return SimpleNamespace(
        root_dir_name=plugin_id,
        name=extra.get("name", plugin_id),
        activated=activated,
        star_cls=instance,
    )


def livingmemory_plugin(engine):
    return SimpleNamespace(initializer=SimpleNamespace(memory_engine=engine))


def mc_chat(event_id="mc:srv:sess:1", text="有人吗", **extra):
    data = {
        "event_id": event_id.split(":")[-1],
        "server_id": "srv",
        "session": "sess",
        "player_name": "Alex",
        "message": text,
        "is_bot": False,
    }
    data.update(extra)
    return ConversationEvent.from_mc_chat(data)


# --- plugin discovery / persona / origin -----------------------------------

def test_find_plugin_matches_exact_dir_or_name_and_skips_inactive():
    lm = object()
    ctx = FakeContext([
        star(LIVINGMEMORY_PLUGIN_ID + "_copy", object()),
        star(LIVINGMEMORY_PLUGIN_ID, lm, activated=False),
    ])
    assert find_activated_plugin(ctx, LIVINGMEMORY_PLUGIN_ID) is None
    ctx = FakeContext([star(LIVINGMEMORY_PLUGIN_ID, lm)])
    assert find_activated_plugin(ctx, LIVINGMEMORY_PLUGIN_ID) is lm
    ctx = FakeContext([star("other-dir", lm, name=LIVINGMEMORY_PLUGIN_ID)])
    assert find_activated_plugin(ctx, LIVINGMEMORY_PLUGIN_ID) is lm
    assert find_activated_plugin(None, LIVINGMEMORY_PLUGIN_ID) is None


def test_resolve_default_persona_id_reads_agent_config_and_fallbacks():
    assert resolve_default_persona_id(FakeContext()) == "Mono"
    assert resolve_default_persona_id(
        FakeContext(config={"provider_settings": {"default_persona_id": "Old"}})
    ) == "Old"
    assert resolve_default_persona_id(
        FakeContext(config=astrbot_cfg("[%None]"))
    ) is None
    assert resolve_default_persona_id(None) is None
    # get_config accepting only the default call still works
    class NoArgContext(FakeContext):
        def get_config(self, umo=""):
            return astrbot_cfg("Mono")
    assert resolve_default_persona_id(NoArgContext(), "") == "Mono"


def test_bridge_group_origin_requires_single_ops_adapter_and_group():
    assert bridge_group_origin(cfg_with()) == "ops-1:GroupMessage:group-1"
    assert bridge_group_origin(cfg_with(group_id="")) == ""
    multi = load_config(
        make_raw(
            bridge={"mapping": [], "ops_group_id": "group-1"},
            adapters={"llm": ["llm-1"], "ops": ["ops-1", "ops-2"]},
        ),
        env={},
    )
    assert bridge_group_origin(multi) == ""


def test_format_experience_text_is_bounded_public_line():
    exp = SimpleNamespace(actor="Alex", server_id="srv", text="有人吗", event_key="k")
    assert format_experience_text(exp) == "[MC公屏·srv] Alex：有人吗"
    assert format_experience_text(SimpleNamespace(actor="", server_id="", text="", event_key="k")) == ""


# --- LivingMemory hook ------------------------------------------------------

async def test_livingmemory_hook_writes_public_experience_with_persona():
    engine = FakeEngine()
    hook = LivingMemoryMemoryHook(cfg_with(), lambda: FakeContext([star(LIVINGMEMORY_PLUGIN_ID, livingmemory_plugin(engine))]))
    exp = SimpleNamespace(
        event_key="mc:srv:sess:7",
        kind=KIND_MC_PUBLIC,
        server_id="srv",
        session_id="sess",
        actor="Alex",
        text="晚上去松林站",
        timestamp=1.0,
    )
    assert await hook(exp) is True
    assert len(engine.calls) == 1
    content, kwargs = engine.calls[0]
    assert content == "[MC公屏·srv] Alex：晚上去松林站"
    assert kwargs["session_id"] == "ops-1:GroupMessage:group-1"
    assert kwargs["persona_id"] == "Mono"
    assert kwargs["visibility"] == "public"
    assert kwargs["importance"] == hook.importance
    meta = kwargs["metadata"]
    assert meta["source"] == "mcagent"
    assert meta["visibility"] == "public"
    assert meta["event_key"] == "mc:srv:sess:7"
    assert meta["actor"] == "Alex"


async def test_livingmemory_hook_uses_mc_origin_without_bridge_group():
    engine = FakeEngine()
    hook = LivingMemoryMemoryHook(cfg_with(group_id=""), lambda: FakeContext([star(LIVINGMEMORY_PLUGIN_ID, livingmemory_plugin(engine))]))
    exp = SimpleNamespace(
        event_key="mc:srv:sess:8", kind=KIND_MC_PUBLIC, server_id="srv",
        session_id="sess", actor="Alex", text="hi", timestamp=1.0,
    )
    assert await hook(exp) is True
    assert engine.calls[0][1]["session_id"] == "mcagent:MC:srv"


async def test_livingmemory_hook_unavailable_when_plugin_missing_or_not_ready():
    hook = LivingMemoryMemoryHook(cfg_with(), lambda: FakeContext([]))
    exp = SimpleNamespace(
        event_key="k", kind=KIND_MC_PUBLIC, server_id="srv",
        session_id="sess", actor="Alex", text="hi", timestamp=1.0,
    )
    with pytest.raises(HookUnavailable):
        await hook(exp)
    not_ready = FakeContext([star(LIVINGMEMORY_PLUGIN_ID, SimpleNamespace(initializer=SimpleNamespace(memory_engine=None)))])
    hook2 = LivingMemoryMemoryHook(cfg_with(), lambda: not_ready)
    with pytest.raises(HookUnavailable):
        await hook2(exp)


async def test_livingmemory_hook_unavailable_when_persona_unresolved():
    engine = FakeEngine()
    ctx = FakeContext(
        [star(LIVINGMEMORY_PLUGIN_ID, livingmemory_plugin(engine))],
        config={"agent": {"config": {"persona": {"persona_id": ""}}}},
    )
    hook = LivingMemoryMemoryHook(cfg_with(), lambda: ctx)
    exp = SimpleNamespace(
        event_key="k", kind=KIND_MC_PUBLIC, server_id="srv",
        session_id="sess", actor="Alex", text="hi", timestamp=1.0,
    )
    with pytest.raises(HookUnavailable):
        await hook(exp)
    assert engine.calls == []


# --- ConversationService integration ---------------------------------------

def build_service(tmp_path, ctx):
    cfg = cfg_with()
    identity = IdentityService(cfg, data_dir=tmp_path)
    state = StateStore(tmp_path / "mono-a.sqlite3")
    from mcagent.privacy import ConsentStore
    privacy = ConsentStore(state, identity)
    service = ConversationService(
        cfg, identity, privacy,
        memory_hook=LivingMemoryMemoryHook(cfg, lambda: ctx),
        participation_hook=CompanionParticipationHook(cfg, lambda: ctx),
        clock=lambda: 1000.0,
    )
    return service


async def test_service_remembers_public_mc_event_through_livingmemory(tmp_path):
    engine = FakeEngine()
    ctx = FakeContext([star(LIVINGMEMORY_PLUGIN_ID, livingmemory_plugin(engine))])
    service = build_service(tmp_path, ctx)
    d = await service.ingest(mc_chat(event_id="mc:srv:sess:11", text="有人在吗"))
    assert d.accepted and d.memory == "remembered"
    # Companion is not loaded in this environment: unavailable, not an error.
    assert d.participation == "unavailable"
    assert len(engine.calls) == 1
    # Forwarded copy of the same event is deduped before the memory hook.
    copy = ConversationEvent(
        kind="qq_group", text="有人在吗", origin_event_id="mc:srv:sess:11",
        adapter_id="ops-1", sender_id="u", group_id="group-1",
    )
    dup = await service.ingest(copy)
    assert not dup.accepted and dup.reason == "duplicate"
    assert len(engine.calls) == 1


async def test_service_maps_livingmemory_failure_to_error_but_keeps_event(tmp_path):
    engine = FakeEngine(fail=True)
    ctx = FakeContext([star(LIVINGMEMORY_PLUGIN_ID, livingmemory_plugin(engine))])
    service = build_service(tmp_path, ctx)
    d = await service.ingest(mc_chat(event_id="mc:srv:sess:12", text="hi"))
    assert d.accepted and d.memory == "error"
    assert d.output_target == "mc_say"


async def test_service_marks_memory_skipped_when_hook_returns_false(tmp_path):
    ctx = FakeContext([])
    service = build_service(tmp_path, ctx)

    async def skip_all(exp):
        return False

    service.memory_hook = skip_all
    d = await service.ingest(mc_chat(event_id="mc:srv:sess:13", text="hi"))
    assert d.accepted and d.memory == "skipped"


# --- Companion hook ---------------------------------------------------------

async def test_companion_hook_reports_unavailable_until_api_exists():
    cfg = cfg_with()
    event = mc_chat()
    decision = SimpleNamespace()
    with pytest.raises(HookUnavailable):
        await CompanionParticipationHook(cfg, lambda: FakeContext([]))(event, decision)
    plugin = SimpleNamespace(extension_api=SimpleNamespace(capabilities=lambda: {"cep": "cep.v2"}))
    ctx = FakeContext([star(COMPANION_PLUGIN_ID, plugin)])
    with pytest.raises(HookUnavailable):
        await CompanionParticipationHook(cfg, lambda: ctx)(event, decision)
    no_api = SimpleNamespace()
    ctx2 = FakeContext([star(COMPANION_PLUGIN_ID, no_api)])
    with pytest.raises(HookUnavailable):
        await CompanionParticipationHook(cfg, lambda: ctx2)(event, decision)
