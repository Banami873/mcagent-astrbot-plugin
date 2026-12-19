from types import SimpleNamespace

from mcagent.config import load_config
from mcagent.conversation import (
    KIND_MC_PUBLIC,
    KIND_QQ_GROUP,
    KIND_QQ_PRIVATE,
    TARGET_MC_SAY,
    TARGET_NONE,
    TARGET_QQ_SESSION,
    ConversationEvent,
    ConversationService,
    RecallPolicy,
    apply_recall_policy,
    resolve_audience,
)
from mcagent.identity import IdentityService
from mcagent.privacy import Audience, ConsentStore, Item
from mcagent.state import StateStore
from tests.conftest import make_raw


def build(tmp_path, *, group_id="group-1", with_privacy=True):
    cfg = load_config(
        make_raw(bridge={"mapping": [], "ops_group_id": group_id}), env={}
    )
    identity = IdentityService(cfg, data_dir=tmp_path)
    identity.self_bind("ops-1", "ops-openid-alex", "Alex")
    state = StateStore(tmp_path / "mono-a.sqlite3")
    privacy = ConsentStore(state, identity) if with_privacy else None
    service = ConversationService(
        cfg, identity, privacy, clock=lambda: 1000.0
    )
    return cfg, identity, privacy, state, service


def items():
    return [
        Item(owner=("ops-1", "ops-openid-alex"), ref="alex:depart_time", text="晚上八点出发", public=False),
        Item(owner=("ops-1", "ops-openid-alex"), ref="alex:destination", text="去松林站", public=False),
        Item(owner=("ops-1", "ops-openid-bob"), ref="bob:secret", text="秘密基地", public=False),
        Item(owner=("ops-1", "ops-openid-alex"), ref="alex:public", text="今天在伐木", public=True),
    ]


def mc_event(event_id="mc:srv:sess:1", text="有人吗", **extra):
    data = {
        "event_id": event_id.split(":")[-1] if event_id else "",
        "server_id": "srv",
        "session": "sess",
        "player_name": "Alex",
        "message": text,
        "is_bot": False,
    }
    data.update(extra)
    return ConversationEvent.from_mc_chat(data)


def qq_event(kind, text, *, sender="ops-openid-alex", event_id="", **extra):
    base = dict(
        kind=kind,
        text=text,
        event_id=event_id,
        adapter_id="ops-1",
        sender_id=sender,
        sender_name="Alex",
        session_id="ops-1:GroupMessage:group-1" if kind == KIND_QQ_GROUP else "ops-1:FriendMessage:" + sender,
    )
    if kind == KIND_QQ_GROUP:
        base["group_id"] = "group-1"
    base.update(extra)
    return ConversationEvent(**base)


def test_feature_flag_defaults_off_and_can_enable(tmp_path):
    cfg = load_config(make_raw(), env={})
    assert cfg.features.conversation is False
    raw = make_raw(features={"conversation": True, "privacy": True})
    enabled = load_config(raw, env={})
    assert enabled.features.conversation is True
    identity = IdentityService(enabled, data_dir=tmp_path)
    state = StateStore(tmp_path / "mono-a.sqlite3")
    service = ConversationService(enabled, identity, ConsentStore(state, identity))
    assert service.recall_for(KIND_QQ_GROUP, group_id="g") == RecallPolicy(False, "public_audience")


# --- deserialize / dedupe ---------------------------------------------------

def test_from_mc_chat_and_resolve_audience():
    event = mc_event(event_id="mc:srv:sess:7", text="hello")
    assert event.kind == KIND_MC_PUBLIC
    assert event.event_id == "mc:srv:sess:7"
    aud = resolve_audience(event)
    assert aud == Audience("mc_public", "")
    assert resolve_audience(qq_event(KIND_QQ_GROUP, "hi")) == Audience("qq_group", "group-1")
    assert resolve_audience(qq_event(KIND_QQ_PRIVATE, "hi")) == Audience(
        "qq_private", "ops-1:ops-openid-alex"
    )
    assert resolve_audience(qq_event(KIND_QQ_GROUP, "hi", group_id="")) is None
    assert resolve_audience(ConversationEvent(kind="unknown", text="x")) is None


def test_dedupe_by_event_id_not_text(tmp_path):
    _, _, _, _, service = build(tmp_path)
    e1 = mc_event(event_id="mc:srv:sess:1", text="重复的话")
    d1 = service.decide(e1)
    assert d1.accepted and d1.reason == "ok"
    # Sender repeats the same text as a new real event -> accepted again.
    e2 = mc_event(event_id="mc:srv:sess:2", text="重复的话")
    assert service.decide(e2).accepted
    # Forwarded copy carries origin_event_id -> duplicate, 1 experience total.
    copy = qq_event(KIND_QQ_GROUP, "重复的话", origin_event_id="mc:srv:sess:1")
    dcopy = service.decide(copy)
    assert not dcopy.accepted and dcopy.reason == "duplicate"
    assert dcopy.output_target == TARGET_NONE and dcopy.experience is None


def test_self_and_empty_rejected(tmp_path):
    _, _, _, _, service = build(tmp_path)
    bot = mc_event(event_id="mc:srv:sess:3", text="我自己说的", is_bot=True)
    d = service.decide(bot)
    assert not d.accepted and d.reason == "self" and d.output_target == TARGET_NONE
    empty = mc_event(event_id="mc:srv:sess:4", text="  \x00 ")
    d2 = service.decide(empty)
    assert not d2.accepted and d2.reason == "empty"
    # Events without stable id are never deduped by text.
    a = mc_event(event_id="", text="same")
    b = mc_event(event_id="", text="same")
    assert service.decide(a).accepted and service.decide(b).accepted


def test_sanitize_control_and_length(tmp_path):
    cfg, _, _, _, service = build(tmp_path)
    event = mc_event(event_id="mc:srv:sess:9", text="a§b\nc\x00d" + "x" * 500)
    d = service.decide(event)
    assert "§" not in d.model_input and "\x00" not in d.model_input
    assert len(d.model_input) <= cfg.limits.chat_max_length


# --- privacy before model input --------------------------------------------

def test_private_chat_only_public_until_granted(tmp_path):
    _, _, privacy, _, service = build(tmp_path)
    owner = ("ops-1", "ops-openid-alex")
    audience = Audience("qq_private", "ops-1:ops-openid-alex")
    assert privacy.grant(owner=owner, item_ref="alex:depart_time", audience=audience, granter=owner).ok

    d = service.decide(
        qq_event(KIND_QQ_PRIVATE, "你在做什么", event_id="qq:m1"),
        items=items(),
    )
    assert d.accepted
    assert sorted(i.ref for i in d.visible_items) == ["alex:depart_time", "alex:public"]
    assert "晚上八点出发" in d.model_input
    assert "去松林站" not in d.model_input and "秘密基地" not in d.model_input
    assert d.recall.allow_private is True and d.recall.reason == "verified_private"
    assert d.output_target == TARGET_QQ_SESSION


def test_group_grant_not_visible_elsewhere_and_recall_fail_closed(tmp_path):
    _, _, privacy, _, service = build(tmp_path)
    owner = ("ops-1", "ops-openid-alex")
    privacy.grant(owner=owner, item_ref="alex:depart_time", audience=Audience("qq_group", "group-1"), granter=owner)

    d_group = service.decide(
        qq_event(KIND_QQ_GROUP, "群里问", event_id="qq:g1"), items=items()
    )
    assert sorted(i.ref for i in d_group.visible_items) == ["alex:depart_time", "alex:public"]
    assert "去松林站" not in d_group.model_input
    assert d_group.recall == RecallPolicy(False, "public_audience")

    # Other group: no grant.
    other = qq_event(KIND_QQ_GROUP, "别的群", event_id="qq:g2", group_id="group-2")
    d_other = service.decide(other, items=items())
    assert [i.ref for i in d_other.visible_items] == ["alex:public"]

    # Private chat has a different audience; the group grant does not apply.
    d_private = service.decide(
        qq_event(KIND_QQ_PRIVATE, "私聊", event_id="qq:p1"), items=items()
    )
    assert [i.ref for i in d_private.visible_items] == ["alex:public"]


def test_bob_cannot_read_alex_private_in_private_chat(tmp_path):
    _, _, privacy, _, service = build(tmp_path)
    owner = ("ops-1", "ops-openid-alex")
    privacy.grant(
        owner=owner,
        item_ref="alex:depart_time",
        audience=Audience("qq_private", "ops-1:ops-openid-alex"),
        granter=owner,
    )
    privacy.grant(
        owner=owner,
        item_ref="alex:depart_time",
        audience=Audience("qq_private", "ops-1:ops-openid-bob"),
        granter=("ops-1", "ops-openid-bob"),  # Bob cannot grant Alex's item
    )
    bob = qq_event(KIND_QQ_PRIVATE, "问", event_id="qq:p2", sender="ops-openid-bob")
    d = service.decide(bob, items=items())
    assert "alex:depart_time" not in [i.ref for i in d.visible_items]
    assert "晚上八点出发" not in d.model_input
    # Bob is unbound -> private recall closed.
    assert d.recall == RecallPolicy(False, "unbound_private")


def test_mc_public_requires_both_mc_and_forwarded_group_audience(tmp_path):
    _, _, privacy, _, service = build(tmp_path, group_id="group-1")
    owner = ("ops-1", "ops-openid-alex")
    # Only group grant -> MC public must not use it.
    privacy.grant(owner=owner, item_ref="alex:depart_time", audience=Audience("qq_group", "group-1"), granter=owner)
    d = service.decide(mc_event(event_id="mc:srv:sess:10", text="问我"), items=items())
    assert "alex:depart_time" not in [i.ref for i in d.visible_items]
    assert "晚上八点出发" not in d.model_input
    assert d.recall == RecallPolicy(False, "public_audience")
    assert d.output_target == TARGET_MC_SAY

    # Only mc_public grant -> still forwarded to group, so still excluded.
    privacy.grant(owner=owner, item_ref="alex:destination", audience=Audience("mc_public", ""), granter=owner)
    d2 = service.decide(mc_event(event_id="mc:srv:sess:11", text="问我"), items=items())
    assert "alex:destination" not in [i.ref for i in d2.visible_items]
    assert "去松林站" not in d2.model_input

    # Both audiences granted -> visible.
    privacy.grant(owner=owner, item_ref="alex:destination", audience=Audience("qq_group", "group-1"), granter=owner)
    d3 = service.decide(mc_event(event_id="mc:srv:sess:12", text="问我"), items=items())
    assert "alex:destination" in [i.ref for i in d3.visible_items]
    assert "去松林站" in d3.model_input


def test_mc_public_without_forwarded_group_uses_mc_audience(tmp_path):
    _, _, privacy, _, service = build(tmp_path, group_id="")
    owner = ("ops-1", "ops-openid-alex")
    privacy.grant(owner=owner, item_ref="alex:depart_time", audience=Audience("mc_public", ""), granter=owner)
    d = service.decide(mc_event(event_id="mc:srv:sess:13", text="问我"), items=items())
    assert "alex:depart_time" in [i.ref for i in d.visible_items]


def test_without_privacy_store_or_unknown_audience_public_only(tmp_path):
    _, _, _, _, service = build(tmp_path, with_privacy=False)
    d = service.decide(qq_event(KIND_QQ_PRIVATE, "hi", event_id="qq:1"), items=items())
    assert [i.ref for i in d.visible_items] == ["alex:public"]
    assert d.recall == RecallPolicy(False, "privacy_unavailable")

    unknown = ConversationEvent(kind="mystery", text="hi")
    d2 = service.decide(unknown, items=items())
    assert d2.accepted
    assert [i.ref for i in d2.visible_items] == ["alex:public"]
    assert d2.recall == RecallPolicy(False, "audience_unknown")
    assert d2.output_target == TARGET_NONE


# --- recall policy ----------------------------------------------------------

def test_recall_policy_matrix(tmp_path):
    cfg, identity, privacy, _, service = build(tmp_path)
    assert service.recall_for(KIND_QQ_PRIVATE, adapter_id="ops-1", user_id="ops-openid-alex") == RecallPolicy(True, "verified_private")
    assert service.recall_for(KIND_QQ_PRIVATE, adapter_id="ops-1", user_id="ops-openid-nobody") == RecallPolicy(False, "unbound_private")
    assert service.recall_for(KIND_QQ_PRIVATE, adapter_id="", user_id="") == RecallPolicy(False, "audience_unknown")
    assert service.recall_for(KIND_QQ_GROUP, group_id="group-1") == RecallPolicy(False, "public_audience")
    assert service.recall_for(KIND_MC_PUBLIC) == RecallPolicy(False, "public_audience")
    assert service.recall_for("mystery") == RecallPolicy(False, "audience_unknown")
    off = ConversationService(cfg, identity, None)
    assert off.recall_for(KIND_QQ_PRIVATE, adapter_id="ops-1", user_id="ops-openid-alex") == RecallPolicy(False, "privacy_unavailable")


def test_apply_recall_policy_strips_livingmemory_blocks():
    block = "<RAG-Faiss-Memory>\n记忆 #1 私密约定\n</RAG-Faiss-Memory>"
    req = SimpleNamespace(
        system_prompt=f"sys {block} tail",
        prompt=f"question {block}",
        extra_user_content_parts=[
            SimpleNamespace(text=f"hello\n{block}"),
            SimpleNamespace(text=block),
            SimpleNamespace(text="keep me"),
        ],
    )
    changed = apply_recall_policy(req, RecallPolicy(False, "public_audience"))
    assert changed == 4
    assert "RAG-Faiss-Memory" not in req.system_prompt
    assert "RAG-Faiss-Memory" not in req.prompt
    assert "私密约定" not in req.system_prompt
    texts = [p.text for p in req.extra_user_content_parts]
    assert texts == ["hello", "keep me"]
    # Allowed private recall leaves everything untouched.
    req2 = SimpleNamespace(
        system_prompt=block,
        prompt=block,
        extra_user_content_parts=[SimpleNamespace(text=block)],
    )
    assert apply_recall_policy(req2, RecallPolicy(True, "verified_private")) == 0
    assert req2.system_prompt == block


# --- hooks: companion / LivingMemory ----------------------------------------

async def test_experience_once_and_hooks_receive_only_filtered_input(tmp_path):
    _, _, _, _, service = build(tmp_path)
    seen_memories = []
    seen_participation = []

    async def memory(experience):
        seen_memories.append(experience)

    async def participate(event, decision):
        seen_participation.append(decision)
        return "在的"

    service.memory_hook = memory
    service.participation_hook = participate

    original = mc_event(event_id="mc:srv:sess:20", text="有人吗")
    first = await service.ingest(original, items=items())
    assert first.accepted and first.reply == "在的"
    assert first.participation == "replied" and first.memory == "remembered"
    assert first.experience is not None and first.experience.event_key == "mc:srv:sess:20"
    # Forwarded copy of the same game event does not trigger a second turn/memory.
    copy = qq_event(KIND_QQ_GROUP, "有人吗", origin_event_id="mc:srv:sess:20")
    second = await service.ingest(copy)
    assert not second.accepted and second.reason == "duplicate"
    assert len(seen_memories) == 1 and len(seen_participation) == 1
    # Private item text never reaches the participation model input.
    assert "晚上八点出发" not in seen_participation[0].model_input
    assert "去松林站" not in seen_participation[0].model_input


async def test_qq_event_uses_native_pipeline_not_extra_turn(tmp_path):
    _, _, _, _, service = build(tmp_path)
    calls = {"part": 0, "mem": 0}

    async def participate(event, decision):
        calls["part"] += 1
        return "ok"

    async def memory(exp):
        calls["mem"] += 1

    service.participation_hook = participate
    service.memory_hook = memory
    d = await service.ingest(qq_event(KIND_QQ_PRIVATE, "私聊", event_id="qq:9"))
    assert d.accepted and d.participation == "native" and d.memory == "skipped"
    assert calls == {"part": 0, "mem": 0}
    assert d.reply is None


async def test_hook_unavailable_or_failing_keeps_forwarding(tmp_path):
    _, _, _, _, service = build(tmp_path)
    # No hooks: accepted event keeps its output target, no model dump fallback.
    d = await service.ingest(mc_event(event_id="mc:srv:sess:30", text="hi"), items=items())
    assert d.accepted and d.output_target == TARGET_MC_SAY
    assert d.participation == "unavailable" and d.memory == "unavailable"
    assert d.reply is None

    async def broken(event, decision):
        raise RuntimeError("companion offline")

    async def broken_memory(exp):
        raise RuntimeError("memory offline")

    service.participation_hook = broken
    service.memory_hook = broken_memory
    d2 = await service.ingest(mc_event(event_id="mc:srv:sess:31", text="hi"))
    assert d2.accepted and d2.output_target == TARGET_MC_SAY
    assert d2.participation == "error" and d2.memory == "error"
    assert d2.reply is None
