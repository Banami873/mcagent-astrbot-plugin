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
