import pytest

from mcagent.approval import ApprovalManager, format_code, hash_code, normalize_code
from mcagent.config import ApprovalConfig

OPS = ("ops-1", "ops-openid-owner")


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def make_mgr(**overrides):
    clock = FakeClock()
    cfg = ApprovalConfig(ttl_seconds=60, code_length=8, max_attempts=3, one_pending_per_admin=True, **overrides)
    codes = iter(["ABCD1234", "WXYZ5678", "EFGH9012"])
    mgr = ApprovalManager(cfg, clock=clock, code_factory=lambda n: next(codes))
    return mgr, clock


def test_code_normalization_and_format():
    assert normalize_code("abcd-1234") == "ABCD1234"
    assert normalize_code("O0I1l") == "00111"
    assert format_code("ABCD1234") == "ABCD-1234"
    assert hash_code("abcd-1234") == hash_code("ABCD1234")


def test_happy_path_consumes_once():
    mgr, _ = make_mgr()
    pending, code = mgr.create("owner", OPS, "mc-main", "op Steve")
    assert code == "ABCD1234" and pending.state == "pending"
    res = mgr.verify_reply("ops-1", "ops-openid-owner", "abcd-1234", "owner")
    assert res.kind == "consumed" and res.pending is pending
    assert pending.state == "consumed"
    # second use is rejected
    again = mgr.verify_reply("ops-1", "ops-openid-owner", "ABCD-1234", "owner")
    assert again.kind != "consumed"


def test_wrong_code_attempts_and_invalidation():
    mgr, _ = make_mgr()
    pending, _ = mgr.create("owner", OPS, "mc-main", "op Steve")
    r1 = mgr.verify_reply("ops-1", "ops-openid-owner", "00000000", "owner")
    assert r1.kind == "wrong_code" and pending.attempts == 1
    r2 = mgr.verify_reply("ops-1", "ops-openid-owner", "00000000", "owner")
    assert r2.kind == "wrong_code" and pending.attempts == 2
    r3 = mgr.verify_reply("ops-1", "ops-openid-owner", "00000000", "owner")
    assert r3.kind == "invalidated" and pending.state == "canceled"
    # even the right code no longer works
    r4 = mgr.verify_reply("ops-1", "ops-openid-owner", "ABCD1234", "owner")
    assert r4.kind != "consumed"


def test_expiry():
    mgr, clock = make_mgr()
    pending, _ = mgr.create("owner", OPS, "mc-main", "op Steve")
    clock.advance(61)
    res = mgr.verify_reply("ops-1", "ops-openid-owner", "ABCD1234", "owner")
    assert res.kind == "expired" and pending.state == "expired"


def test_non_admin_and_wrong_identity():
    mgr, _ = make_mgr()
    pending, _ = mgr.create("owner", OPS, "mc-main", "op Steve")
    assert mgr.verify_reply("ops-1", "someone-else", "ABCD1234", None).kind == "not_admin"
    # same admin name but from the LLM adapter identity -> not allowed
    assert mgr.verify_reply("llm-1", "llm-openid-owner", "ABCD1234", "owner").kind == "not_admin"
    assert pending.state == "pending"


def test_one_pending_per_admin_cancels_old():
    mgr, _ = make_mgr()
    p1, _ = mgr.create("owner", OPS, "mc-main", "op Steve")
    p2, _ = mgr.create("owner", OPS, "mc-main", "deop Steve")
    assert p1.state == "canceled" and p2.state == "pending"
    res = mgr.verify_reply("ops-1", "ops-openid-owner", "WXYZ5678", "owner")
    assert res.kind == "consumed" and res.pending is p2


def test_no_pending():
    mgr, _ = make_mgr()
    assert mgr.verify_reply("ops-1", "ops-openid-owner", "ABCD1234", "owner").kind == "no_pending"
