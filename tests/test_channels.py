import asyncio

from mcagent.approval import ApprovalConfig, ApprovalManager
from mcagent.channels import QQPrivateApprovalChannel


def make_pending():
    manager = ApprovalManager(ApprovalConfig(ttl_seconds=60, code_length=8), code_factory=lambda n: "ABCD2345")
    pending, code = manager.create(
        admin_name="owner",
        ops_identity=("ops-1", "ops-user"),
        server_id="mc-main",
        command="op Steve",
        tier="T2",
    )
    return pending, code


def test_delivers_code_to_ops_private_chat():
    sent = []

    async def sender(adapter_id, user_id, text):
        sent.append((adapter_id, user_id, text))
        return True

    channel = QQPrivateApprovalChannel(sender)
    pending, code = make_pending()
    ok = asyncio.run(channel.deliver(pending, code))
    assert ok is True
    assert len(sent) == 1
    adapter_id, user_id, text = sent[0]
    assert (adapter_id, user_id) == ("ops-1", "ops-user")
    assert "ABCD-2345" in text
    assert "op Steve" in text
    assert pending.request_id in text or "op Steve" in text


def test_delivery_failure_returns_false():
    async def sender(adapter_id, user_id, text):
        raise RuntimeError("platform down")

    channel = QQPrivateApprovalChannel(sender)
    pending, code = make_pending()
    assert asyncio.run(channel.deliver(pending, code)) is False


def test_sender_false_propagates():
    async def sender(adapter_id, user_id, text):
        return False

    channel = QQPrivateApprovalChannel(sender)
    pending, code = make_pending()
    assert asyncio.run(channel.deliver(pending, code)) is False


def test_no_qq_identity_skips_delivery():
    sent = []

    async def sender(adapter_id, user_id, text):
        sent.append((adapter_id, user_id, text))
        return True

    manager = ApprovalManager(ApprovalConfig(ttl_seconds=60, code_length=8), code_factory=lambda n: "ABCD2345")
    pending, code = manager.create(
        admin_name="owner",
        ops_identity=("", ""),
        server_id="mc-main",
        command="op Steve",
        tier="T2",
        requester="Mod",
    )
    channel = QQPrivateApprovalChannel(sender)
    assert asyncio.run(channel.deliver(pending, code)) is False
    assert sent == []
