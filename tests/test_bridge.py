from mcagent.audit import AuditLog
from mcagent.bridge import Bridge, sanitize_text
from mcagent.config import load_config
from mcagent.identity import IdentityService
from tests.conftest import make_raw


class FakeLink:
    def __init__(self):
        self.requests = []

    async def request(self, method, params=None, timeout=None):
        self.requests.append((method, params))
        return {"sent": True}


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def build(tmp_path, **raw_overrides):
    cfg = load_config(make_raw(**raw_overrides), env={})
    identity = IdentityService(cfg, data_dir=tmp_path)
    link = FakeLink()
    sent = []

    async def send_group(line):
        sent.append(line)

    clock = FakeClock()
    bridge = Bridge(cfg, identity, link, AuditLog(tmp_path / "audit"), send_group, clock=clock)
    return bridge, identity, link, sent, clock


def test_sanitize():
    assert sanitize_text("  a§b\nc\x00d  ") == "ab cd"
    assert sanitize_text("x" * 300, 256).endswith("…")
    assert len(sanitize_text("x" * 300, 256)) == 256


async def test_mc_to_qq(tmp_path):
    bridge, _, _, sent, clock = build(tmp_path)
    await bridge.on_mc_chat({"player_name": "Steve", "message": "hello §world", "is_bot": False})
    assert sent == ["[MC] Steve: hello world"]
    # bots are ignored
    await bridge.on_mc_chat({"player_name": "Bot", "message": "hi", "is_bot": True})
    assert len(sent) == 1
    # rate limit (3/s default -> spacing 0.33s)
    clock.now += 1.0
    await bridge.on_mc_chat({"player_name": "Steve", "message": "again"})
    assert len(sent) == 2
    await bridge.on_mc_chat({"player_name": "Steve", "message": "too fast"})
    assert len(sent) == 2


async def test_qq_to_mc_mapped(tmp_path):
    bridge, _, link, _, clock = build(tmp_path)
    await bridge.on_qq_group_message("ops-1", "ops-openid-alex", "Alex群名片", "大家好")
    assert len(link.requests) == 1
    method, params = link.requests[0]
    assert method == "chat.send"
    assert params["text"] == "[QQ] Alex: 大家好"
    assert params["idempotency_key"]
    # rate limit 1/s
    await bridge.on_qq_group_message("ops-1", "ops-openid-alex", "Alex群名片", "第二句")
    assert len(link.requests) == 1
    clock.now += 1.1
    await bridge.on_qq_group_message("ops-1", "ops-openid-alex", "Alex群名片", "第二句")
    assert len(link.requests) == 2


async def test_qq_to_mc_unmapped(tmp_path):
    bridge, identity, link, _, _ = build(tmp_path)
    replies = []

    async def reply(text):
        replies.append(text)

    await bridge.on_qq_group_message("ops-1", "openid-new", "新人", "你好", reply=reply)
    assert link.requests == []
    assert replies and "绑定" in replies[0]
    assert identity.resolve("ops-1", "openid-new").role == "unmapped"
    assert len(identity.pending_list()) == 1


async def test_admin_can_send_with_mc_name(tmp_path):
    bridge, _, link, _, _ = build(tmp_path)
    await bridge.on_qq_group_message("ops-1", "ops-openid-owner", "群主", "hi")
    assert link.requests[0][1]["text"] == "[QQ] Steve: hi"


# --- G02 / G02d: #mc trigger, offline signature, dedupe ---

def build2(tmp_path, **bridge_overrides):
    bridge_cfg = {
        "mapping": [{"adapter_id": "ops-1", "user_id": "ops-openid-alex", "mc_name": "Alex"}],
        "ops_group_id": "group-1",
    }
    bridge_cfg.update(bridge_overrides)
    cfg = load_config(make_raw(bridge=bridge_cfg), env={})
    identity = IdentityService(cfg, data_dir=tmp_path)
    link = FakeLink()
    sent = []

    async def send_group(line):
        sent.append(line)

    clock = FakeClock()
    bridge = Bridge(cfg, identity, link, AuditLog(tmp_path / "audit"), send_group, clock=clock)
    return bridge, identity, link, sent, clock


async def test_trigger_prefix_required_and_stripped(tmp_path):
    bridge, identity, link, _, clock = build2(tmp_path)
    identity.sync_online(["Alex"])
    await bridge.handle_qq_group_message("ops-1", "ops-openid-alex", "Alex", "#mc 我马上就来")
    assert len(link.requests) == 1
    assert link.requests[0][1]["text"] == "[QQ] Alex: 我马上就来"
    for bad in ["无前缀闲聊", "#mc", "#mc   ", "句中才出现 #mc 内容", "#mcx 内容", "@mono 你好"]:
        clock.now += 2.0
        await bridge.handle_qq_group_message("ops-1", "ops-openid-alex", "Alex", bad)
    assert len(link.requests) == 1


async def test_offline_signature_format(tmp_path):
    bridge, identity, link, _, clock = build2(tmp_path)
    identity.on_player_join("Bobby", ts=10.0)
    identity.on_player_leave("Bobby")
    identity.on_player_join("Alex", ts=20.0)
    identity.on_player_leave("Alex")
    identity.sync_online([])
    await bridge.handle_qq_group_message("ops-1", "ops-openid-alex", "Alex", "#mc 我等会来")
    assert link.requests[0][1]["text"] == "[QQ·离线] Alex：我等会来"
    # unknown online state must not pretend offline
    identity.mark_online_unknown()
    clock.now += 2.0
    await bridge.handle_qq_group_message("ops-1", "ops-openid-alex", "Alex", "#mc 我再等等")
    assert len(link.requests) == 1
    # multiple online -> no forwarding
    identity.sync_online(["Alex", "Bobby"])
    identity.self_bind("ops-1", "ops-openid-alex", "Bobby")
    clock.now += 2.0
    await bridge.handle_qq_group_message("ops-1", "ops-openid-alex", "Alex", "#mc 谁能收到")
    assert len(link.requests) == 1


async def test_duplicate_mc_and_qq_delivery_forwarded_once(tmp_path):
    bridge, identity, link, sent, clock = build2(tmp_path)
    identity.sync_online(["Alex"])
    data = {"player_name": "Steve", "message": "hello", "is_bot": False, "event_id": 7, "server_id": "mc-main", "session": "s1"}
    await bridge.on_mc_chat(data)
    await bridge.on_mc_chat(dict(data))
    clock.now += 1.0
    await bridge.on_mc_chat({**data, "message": "hello again", "event_id": 8})
    assert sent == ["[MC] Steve: hello", "[MC] Steve: hello again"]
    await bridge.handle_qq_group_message("ops-1", "ops-openid-alex", "Alex", "#mc hi", message_id="m1")
    await bridge.handle_qq_group_message("ops-1", "ops-openid-alex", "Alex", "#mc hi", message_id="m1")
    assert len(link.requests) == 1


async def test_qq_group_unmapped_without_prefix_only_prompts_binding(tmp_path):
    bridge, identity, link, _, clock = build2(tmp_path)
    replies = []

    async def reply(text):
        replies.append(text)

    await bridge.handle_qq_group_message("ops-1", "openid-new", "新人", "#mc 你好", reply=reply)
    assert link.requests == []
    assert replies and "绑定" in replies[0]
