import asyncio

from mcagent.approval import ApprovalManager
from mcagent.approval_flow import ApprovalFlow
from mcagent.audit import AuditLog
from mcagent.channels import DualApprovalChannel, MCPrivateApprovalChannel, QQPrivateApprovalChannel
from mcagent.config import load_config
from mcagent.identity import IdentityService
from mcagent.pipeline import PolicyEngine
from mcagent.rules import CommandPolicy
from mcagent.small_ai import UnavailableSmallAI
from mcagent.state import StateStore
from tests.conftest import POLICY_PATH, make_raw


class FakeChannel:
    name = "fake"

    def __init__(self, ok=True):
        self.ok = ok
        self.delivered = []

    async def deliver(self, pending, code):
        self.delivered.append((pending, code))
        return self.ok


class FakeRunner:
    def __init__(self):
        self.calls = []

    async def __call__(self, canonical, actor, proof, idempotency_key):
        self.calls.append((canonical, actor, proof, idempotency_key))
        return "已执行：ok"


def make_flow(tmp_path, *, channel=None, runner=None, notify=None):
    raw = make_raw(
        owner_name="owner",
        admins=[
            {
                "name": "owner",
                "mc_name": "Steve",
                "identities": [
                    {"adapter_id": "llm-1", "user_id": "llm-openid-owner"},
                    {"adapter_id": "ops-1", "user_id": "ops-openid-owner"},
                ],
            },
            {
                "name": "Mod",
                "mc_name": "Mod",
                "identities": [
                    {"adapter_id": "llm-1", "user_id": "llm-openid-mod"},
                    {"adapter_id": "ops-1", "user_id": "ops-openid-mod"},
                ],
            },
        ],
    )
    cfg = load_config(raw, env={})
    state = StateStore(tmp_path / "mono-a.sqlite3")
    approval = ApprovalManager(cfg.approval, state=state, code_factory=lambda n: "ABCD1234")
    identity = IdentityService(cfg, data_dir=tmp_path)
    audit = AuditLog(tmp_path / "audit", enabled=True)
    engine = PolicyEngine(
        cfg, CommandPolicy.load(POLICY_PATH), approval, identity, UnavailableSmallAI(), audit
    )
    channel = channel or FakeChannel()
    runner = runner or FakeRunner()
    notified = []

    async def _notify(umo, text):
        notified.append((umo, text))

    async def _notify_default(umo, text):
        notified.append((umo, text))
        if notify is not None:
            await notify(umo, text)

    flow = ApprovalFlow(
        config=cfg,
        policy_engine=engine,
        approval=approval,
        channel=channel,
        audit=audit,
        execute_command=runner,
        notify_origin=_notify_default,
    )
    return cfg, state, identity, approval, engine, channel, runner, notified, flow


def audit_lines(tmp_path):
    import json

    files = list((tmp_path / "audit").glob("audit-*.jsonl"))
    assert files
    return [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]


async def test_request_requires_owner_and_executes_only_on_owner_decision(tmp_path):
    cfg, state, identity, approval, engine, channel, runner, notified, flow = make_flow(tmp_path)
    try:
        mod = identity.resolve("llm-1", "llm-openid-mod")
        outcome = await flow.request(
            mod,
            "/op Steve",
            server_id="mc-main",
            proxy="mono",
            origin_umo="ops-1:GroupMessage:group-1",
            origin="llm_tool",
        )
        assert outcome.action == "need_approval" and outcome.delivered
        pending = outcome.pending
        assert pending.approver == "owner" and pending.admin_name == "owner"
        assert pending.requester == "Mod" and pending.proxy == "mono"
        assert pending.admin_identity == ("ops-1", "ops-openid-owner")
        assert channel.delivered and channel.delivered[0][0].request_id == pending.request_id
        code = channel.delivered[0][1]

        # 发起人自己的 QQ 回复不能批准
        bad = await flow.decide_qq("ops-1", "ops-openid-mod", code, "Mod")
        assert bad.result.kind in {"not_admin", "no_pending"} and not bad.execution_text
        assert runner.calls == []

        # 服主 QQ 验证码批准：只执行一次，结果通知回原会话
        good = await flow.decide_qq("ops-1", "ops-openid-owner", code, "owner")
        assert good.result.kind == "consumed"
        assert "已执行：ok" in good.execution_text
        assert len(runner.calls) == 1
        canonical, actor, proof, key = runner.calls[0]
        assert canonical == "op Steve" and actor.name == "owner"
        assert proof["admin"] == "owner" and proof["request_id"] == pending.request_id
        assert key and len(key) >= 8
        assert notified and notified[0][0] == "ops-1:GroupMessage:group-1"

        # 同一申请再次调用不得二次执行
        again = await flow.execute_approved(pending)
        assert "已处理或不可再次执行" in again
        assert len(runner.calls) == 1
        second = await flow.decide_qq("ops-1", "ops-openid-owner", code, "owner")
        assert second.result.kind in {"already_processed", "no_pending"} and not second.execution_text

        lines = audit_lines(tmp_path)
        kinds = [line.get("kind") for line in lines]
        assert "approval.created" in kinds and "approval.prompted" in kinds
        assert "approval.reply" in kinds and "approval.consumed" in kinds
        assert all("ABCD1234" not in str(line) for line in lines)
    finally:
        state.close()


async def test_delivery_failure_cancels_and_never_executes(tmp_path):
    cfg, state, identity, approval, engine, channel, runner, notified, flow = make_flow(
        tmp_path, channel=FakeChannel(ok=False)
    )
    try:
        mod = identity.resolve("llm-1", "llm-openid-mod")
        outcome = await flow.request(mod, "op Steve", server_id="mc-main", origin_umo="umo")
        assert outcome.action == "deny" and outcome.delivery_failed
        assert outcome.pending is not None and outcome.pending.state == "canceled"
        assert not notified
        denied = await flow.decide_mc(outcome.pending.request_id, "approve", "owner")
        assert denied.result.kind in {"canceled", "expired", "already_processed"}
        assert runner.calls == []
        lines = audit_lines(tmp_path)
        assert any(line.get("kind") == "approval.delivery_failed" for line in lines)
        assert any(
            line.get("kind") == "policy.decision" and line.get("decision") == "need_approval"
            for line in lines
        )
    finally:
        state.close()


async def test_mc_decision_only_owner_and_reject_does_not_execute(tmp_path):
    cfg, state, identity, approval, engine, channel, runner, notified, flow = make_flow(tmp_path)
    try:
        mod = identity.resolve("llm-1", "llm-openid-mod")
        outcome = await flow.request(mod, "kick Alex", server_id="mc-main")
        request_id = outcome.pending.request_id

        bad = await flow.decide_mc(request_id, "approve", "Mod")
        assert bad.result.kind == "not_admin" and not bad.execution_text
        assert runner.calls == []

        rejected = await flow.decide_mc(request_id, "reject", "owner")
        assert rejected.result.kind == "rejected" and not rejected.execution_text
        assert runner.calls == []
        assert approval.get(request_id)["state"] == "rejected"
        assert approval.claim_execution(request_id) is False

        after = await flow.decide_mc(request_id, "approve", "owner")
        assert after.result.kind == "already_processed" and runner.calls == []
    finally:
        state.close()


async def test_no_pending_reply_is_not_audited_as_approval_decision(tmp_path):
    cfg, state, identity, approval, engine, channel, runner, notified, flow = make_flow(tmp_path)
    try:
        res = await flow.decide_qq("ops-1", "ops-openid-owner", "ABCD1234", "owner")
        assert res.result.kind == "no_pending"
        files = list((tmp_path / "audit").glob("audit-*.jsonl"))
        for path in files:
            assert "approval.reply" not in path.read_text(encoding="utf-8")
    finally:
        state.close()


def test_dual_channel_failure_only_when_all_sides_fail(tmp_path):
    calls = []

    async def qq_fail(a, u, t):
        calls.append("qq")
        return False

    async def mc_ok(p, t):
        calls.append("mc")
        return True

    async def both_fail(a, u, t):
        return False

    async def mc_fail(p, t):
        return False

    mgr = ApprovalManager(load_config(make_raw(owner_name="owner"), env={}).approval)
    pending, code = mgr.create("owner", ("ops-1", "ops-openid-owner"), "mc-main", "ban Bob")
    one = DualApprovalChannel(QQPrivateApprovalChannel(qq_fail), MCPrivateApprovalChannel(mc_ok))
    assert asyncio.run(one.deliver(pending, code)) is True
    two = DualApprovalChannel(
        QQPrivateApprovalChannel(both_fail), MCPrivateApprovalChannel(mc_fail)
    )
    assert asyncio.run(two.deliver(pending, code)) is False
