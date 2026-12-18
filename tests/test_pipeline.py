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
    cfg = load_config(make_raw(**raw_overrides), env={})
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


async def test_t2_denied_when_admin_has_no_ops_identity(tmp_path):
    raw = make_raw(
        admins=[
            {
                "name": "owner",
                "mc_name": "Steve",
                "identities": [{"adapter_id": "llm-1", "user_id": "llm-openid-owner"}],
            }
        ]
    )
    _, identity, engine, _ = build(tmp_path, **raw)
    d = await engine.evaluate(identity.resolve("llm-1", "llm-openid-owner"), "op Steve", "mc-main")
    assert d.action == "deny" and "ops" in d.reason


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
