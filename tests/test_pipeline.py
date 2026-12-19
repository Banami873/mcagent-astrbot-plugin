import json

from mcagent.approval import ApprovalManager
from mcagent.audit import AuditLog
from mcagent.config import load_config
from mcagent.identity import IdentityService
from mcagent.pipeline import PolicyEngine
from mcagent.rules import CommandPolicy
from mcagent.small_ai import SmallAIVerdict, UnavailableSmallAI
from tests.conftest import POLICY_PATH, TOKEN, make_raw


class FakeAI:
    def __init__(self, verdict, reason="test"):
        self.verdict = verdict
        self.reason = reason
        self.calls = []

    async def review(self, command, entry):
        self.calls.append((command, entry.get("path")))
        return SmallAIVerdict(self.verdict, self.reason)


def build(tmp_path, ai=None, **raw_overrides):
    raw = make_raw(owner_name="owner")
    raw.update(raw_overrides)
    cfg = load_config(raw, env={})
    policy = CommandPolicy.load(POLICY_PATH)
    approval = ApprovalManager(cfg.approval, clock=lambda: 1000.0, code_factory=lambda n: "ABCD1234")
    identity = IdentityService(cfg, data_dir=tmp_path)
    audit = AuditLog(tmp_path / "audit", enabled=True)
    engine = PolicyEngine(cfg, policy, approval, identity, ai or UnavailableSmallAI(), audit)
    return cfg, identity, engine, audit


async def test_non_admin_is_denied(tmp_path):
    _, identity, engine, _ = build(tmp_path)
    member = identity.resolve("ops-1", "ops-openid-alex", "Alex")
    d = await engine.evaluate(member, "list", "mc-main")
    assert d.action == "deny" and "管理员" in d.reason


async def test_t0_executes(tmp_path):
    _, identity, engine, _ = build(tmp_path)
    admin = identity.resolve("llm-1", "llm-openid-owner")
    d = await engine.evaluate(admin, "list", "mc-main")
    assert d.action == "execute" and d.tier == "T0"


async def test_t1_without_ai_review_executes(tmp_path):
    _, identity, engine, _ = build(tmp_path)
    admin = identity.resolve("llm-1", "llm-openid-owner")
    d = await engine.evaluate(admin, "weather clear", "mc-main")
    assert d.action == "execute" and d.tier == "T1"


async def test_t1_grey_ai_allow_deny_need_approval(tmp_path):
    admin_actor = lambda identity: identity.resolve("llm-1", "llm-openid-owner")

    _, identity, engine, _ = build(tmp_path, ai=FakeAI("allow"))
    d = await engine.evaluate(admin_actor(identity), "give @s bread 16", "mc-main")
    assert d.action == "execute" and d.tier == "T1"

    _, identity, engine, _ = build(tmp_path, ai=FakeAI("deny", "可疑"))
    d = await engine.evaluate(admin_actor(identity), "give @s bread 16", "mc-main")
    assert d.action == "deny" and "小 AI" in d.reason

    _, identity, engine, _ = build(tmp_path, ai=FakeAI("need_approval", "要人看"))
    d = await engine.evaluate(admin_actor(identity), "give @s bread 16", "mc-main")
    assert d.action == "need_approval" and d.pending is not None


async def test_t1_grey_ai_unavailable_fail_closed(tmp_path):
    _, identity, engine, _ = build(tmp_path)
    d = await engine.evaluate(identity.resolve("llm-1", "llm-openid-owner"), "weather rain 100", "mc-main")
    assert d.action == "need_approval"  # default: need_approval

    _, identity, engine, _ = build(tmp_path, approval={"ai_unavailable_action": "deny"})
    d = await engine.evaluate(identity.resolve("llm-1", "llm-openid-owner"), "weather rain 100", "mc-main")
    assert d.action == "deny"


async def test_t1_constraint_violation_denied(tmp_path):
    _, identity, engine, _ = build(tmp_path)
    admin = identity.resolve("llm-1", "llm-openid-owner")
    for cmd in ["give @a bread 16", "give @s bread 65", "weather rain 9999"]:
        d = await engine.evaluate(admin, cmd, "mc-main")
        assert d.action == "deny", cmd


async def test_t2_creates_pending_for_ops_identity(tmp_path):
    _, identity, engine, _ = build(tmp_path)
    admin = identity.resolve("llm-1", "llm-openid-owner")
    d = await engine.evaluate(admin, "/op Steve", "mc-main")
    assert d.action == "need_approval" and d.pending is not None
    assert d.pending.admin_identity == ("ops-1", "ops-openid-owner")
    assert d.pending.command == "op Steve" and d.code == "ABCD1234"
    assert d.pending.state == "pending"


async def test_t2_denied_when_owner_not_configured(tmp_path):
    """旧的自批路径已删除：owner_name 留空时所有需审批的命令都 fail-closed。"""

    raw = make_raw(owner_name="")
    cfg, identity, engine, _ = build(tmp_path, **raw)
    assert cfg.owner_name == ""
    admin = identity.resolve("llm-1", "llm-openid-owner")
    d = await engine.evaluate(admin, "op Steve", "mc-main")
    assert d.action == "deny" and "owner_name" in d.reason
    assert d.pending is None
    d2 = await engine.evaluate(admin, "give @s bread 16", "mc-main")  # T1 grey -> need approval
    assert d2.action == "deny" and "owner_name" in d2.reason


async def test_requester_and_proxy_recorded_separately_from_approver(tmp_path):
    _, identity, engine, _ = build(tmp_path, **_two_admins_raw())
    mod = identity.resolve("llm-1", "llm-openid-mod")
    d = await engine.evaluate(mod, "op Steve", "mc-main", proxy="mono")
    assert d.action == "need_approval" and d.pending is not None
    assert d.pending.admin_name == "owner" and d.pending.approver == "owner"
    assert d.pending.requester == "Mod" and d.pending.proxy == "mono"


async def test_t3_and_unknown_denied(tmp_path):
    _, identity, engine, _ = build(tmp_path)
    admin = identity.resolve("llm-1", "llm-openid-owner")
    for cmd in ["execute as @a run op", "function foo:bar", "setblock 0 0 0 stone", "heal Steve"]:
        d = await engine.evaluate(admin, cmd, "mc-main")
        assert d.action == "deny", cmd


async def test_audit_contains_no_code_or_token(tmp_path):
    _, identity, engine, _ = build(tmp_path)
    admin = identity.resolve("llm-1", "llm-openid-owner")
    d = await engine.evaluate(admin, "op Steve", "mc-main")
    assert d.action == "need_approval"
    files = list((tmp_path / "audit").glob("audit-*.jsonl"))
    assert files, "audit file should exist"
    content = files[0].read_text(encoding="utf-8")
    assert "ABCD1234" not in content
    assert TOKEN not in content
    lines = [json.loads(line) for line in content.splitlines()]
    assert any(line.get("kind") == "policy.decision" and line.get("decision") == "need_approval" for line in lines)
    assert any(line.get("kind") == "approval.created" for line in lines)


def _two_admins_raw(**overrides):
    return make_raw(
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
        owner_name="owner",
        **overrides,
    )


async def test_owner_is_the_only_approver_for_other_admins(tmp_path):
    _, identity, engine, _ = build(tmp_path, **_two_admins_raw())
    mod = identity.resolve("llm-1", "llm-openid-mod")
    d = await engine.evaluate(mod, "/op Steve", "mc-main")
    assert d.action == "need_approval" and d.pending is not None
    assert mod.name == "Mod" and mod.role == "admin"
    assert d.pending.admin_name == "owner"
    assert d.pending.admin_identity == ("ops-1", "ops-openid-owner")
    assert d.pending.requester == "Mod"


async def test_owner_without_qq_identity_still_creates_pending_for_mc_channel(tmp_path):
    raw = make_raw(
        owner_name="owner",
        admins=[
            {
                "name": "owner",
                "mc_name": "Steve",
                "identities": [{"adapter_id": "llm-1", "user_id": "llm-openid-owner"}],
            },
            {
                "name": "Mod",
                "mc_name": "Mod",
                "identities": [{"adapter_id": "llm-1", "user_id": "llm-openid-mod"}],
            },
        ],
    )
    _, identity, engine, _ = build(tmp_path, **raw)
    d = await engine.evaluate(identity.resolve("llm-1", "llm-openid-mod"), "op Steve", "mc-main")
    assert d.action == "need_approval" and d.pending is not None
    assert d.pending.admin_name == "owner"
    assert d.pending.admin_identity == ("", "")
    assert d.pending.requester == "Mod"


async def test_requester_qq_reply_rejected_and_owner_reply_accepted(tmp_path):
    _, identity, engine, _ = build(tmp_path, **_two_admins_raw())
    d = await engine.evaluate(identity.resolve("llm-1", "llm-openid-mod"), "op Steve", "mc-main")
    pending = d.pending
    mgr = engine.approval

    # 发起人 Mod 自己的 QQ 不能批
    bad = mgr.verify_reply("ops-1", "ops-openid-mod", d.code, "Mod")
    assert bad.kind in {"no_pending", "not_admin"}
    assert mgr.decide_mc(pending.request_id, "approve", "Mod").kind == "not_admin"

    # 服主 QQ 回复验证码可批
    good = mgr.verify_reply("ops-1", "ops-openid-owner", d.code, "owner")
    assert good.kind == "consumed" and good.pending is pending


async def test_owner_can_approve_in_mc_and_other_cannot(tmp_path):
    _, identity, engine, _ = build(tmp_path, **_two_admins_raw())
    d1 = await engine.evaluate(identity.resolve("llm-1", "llm-openid-mod"), "op Steve", "mc-main")
    assert engine.approval.decide_mc(d1.pending.request_id, "approve", "Mod").kind == "not_admin"
    assert engine.approval.decide_mc(d1.pending.request_id, "approve", "owner").kind == "approved"

    d2 = await engine.evaluate(identity.resolve("llm-1", "llm-openid-mod"), "kick Alex", "mc-main")
    assert engine.approval.decide_mc(d2.pending.request_id, "reject", "owner").kind == "rejected"
