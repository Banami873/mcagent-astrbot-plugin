import asyncio
import threading

from mcagent.approval import ApprovalConfig, ApprovalManager
from mcagent.channels import DualApprovalChannel, MCPrivateApprovalChannel, QQPrivateApprovalChannel
from mcagent.state import StateStore

OPS = ("ops-1", "ops-openid-owner")


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def make(tmp_path, state=None, clock=None, code="ABCD1234"):
    st = state or StateStore(tmp_path / "mono-a.sqlite3")
    clock = clock or FakeClock()
    cfg = ApprovalConfig(ttl_seconds=60, code_length=8, max_attempts=3, one_pending_per_admin=True)
    mgr = ApprovalManager(cfg, clock=clock, code_factory=lambda n: code, state=st)
    return mgr, st, clock


def test_decision_approved_once_and_claim_execution_atomically(tmp_path):
    mgr, st, clock = make(tmp_path)
    pending, code = mgr.create("owner", OPS, "mc-main", "ban Bob", tier="T2")
    res = mgr.verify_reply("ops-1", "ops-openid-owner", code, "owner")
    assert res.kind == "consumed"
    assert mgr.claim_execution(pending.request_id) is True
    assert mgr.claim_execution(pending.request_id) is False
    mgr.finish_execution(pending.request_id, "done", "executed=1")
    rec = mgr.get(pending.request_id)
    assert rec["state"] == "consumed" and rec["execution_state"] == "done"
    st.close()


def test_mc_reject_ends_request_and_blocks_execution(tmp_path):
    mgr, st, clock = make(tmp_path)
    pending, _ = mgr.create("owner", OPS, "mc-main", "ban Bob", tier="T2")
    r = mgr.decide_mc(pending.request_id, "reject", "owner")
    assert r.kind == "rejected"
    assert mgr.claim_execution(pending.request_id) is False
    # QQ code reply afterwards only says already handled
    again = mgr.verify_reply("ops-1", "ops-openid-owner", "ABCD1234", "owner")
    assert again.kind != "consumed"
    st.close()


def test_non_owner_and_invalid_request_rejected(tmp_path):
    mgr, st, _ = make(tmp_path)
    pending, _ = mgr.create("owner", OPS, "mc-main", "ban Bob", tier="T2")
    assert mgr.decide_mc(pending.request_id, "approve", "other-admin").kind == "not_admin"
    assert mgr.decide_mc("no-such-id", "approve", "owner").kind == "no_pending"
    assert mgr.claim_execution(pending.request_id) is False
    st.close()


def test_expired_request_cannot_be_approved_or_claimed(tmp_path):
    mgr, st, clock = make(tmp_path)
    pending, _ = mgr.create("owner", OPS, "mc-main", "ban Bob", tier="T2")
    clock.now += 61
    assert mgr.decide_mc(pending.request_id, "approve", "owner").kind == "expired"
    assert mgr.claim_execution(pending.request_id) is False
    st.close()


def test_wrong_code_attempts_persisted_in_state(tmp_path):
    mgr, st, _ = make(tmp_path)
    pending, _ = mgr.create("owner", OPS, "mc-main", "ban Bob", tier="T2")
    assert mgr.verify_reply("ops-1", "ops-openid-owner", "00000000", "owner").kind == "wrong_code"
    assert mgr.verify_reply("ops-1", "ops-openid-owner", "00000000", "owner").kind == "wrong_code"
    assert mgr.get(pending.request_id)["attempts"] == 2
    st.close()
    st2 = StateStore(tmp_path / "mono-a.sqlite3")
    mgr2, st2, _ = make(tmp_path, state=st2, clock=None)
    rec = mgr2.get(pending.request_id)
    assert rec["attempts"] == 2 and rec["state"] == "invalidated"
    st2.close()


def test_decide_mc_after_restart_reports_invalidated(tmp_path):
    mgr, st, clock = make(tmp_path)
    pending, _ = mgr.create("owner", OPS, "mc-main", "ban Bob", tier="T2")
    st.close()
    st2 = StateStore(tmp_path / "mono-a.sqlite3")
    mgr2, st2, _ = make(tmp_path, state=st2, clock=clock)
    res = mgr2.decide_mc(pending.request_id, "approve", "owner")
    assert res.kind == "invalidated" and res.pending is None
    assert mgr2.claim_execution(pending.request_id) is False
    st2.close()


def test_restart_invalidates_pending_and_blocks_old_request(tmp_path):
    mgr, st, clock = make(tmp_path)
    pending, _ = mgr.create("owner", OPS, "mc-main", "ban Bob", tier="T2")
    st.close()
    st2 = StateStore(tmp_path / "mono-a.sqlite3")
    mgr2, st2, clock2 = make(tmp_path, state=st2, clock=clock)
    assert mgr2.claim_execution(pending.request_id) is False
    assert mgr2.decide_mc(pending.request_id, "approve", "owner").kind != "approved"
    rec = mgr2.get(pending.request_id)
    assert rec["state"] == "invalidated"
    st2.close()


def test_restart_after_approved_claim_marks_result_unknown_never_reexecutes(tmp_path):
    mgr, st, clock = make(tmp_path)
    pending, _ = mgr.create("owner", OPS, "mc-main", "ban Bob", tier="T2")
    mgr.verify_reply("ops-1", "ops-openid-owner", "ABCD1234", "owner")
    assert mgr.claim_execution(pending.request_id) is True
    # crash before finish_execution
    st.close()
    st2 = StateStore(tmp_path / "mono-a.sqlite3")
    mgr2, st2, _ = make(tmp_path, state=st2, clock=clock)
    assert mgr2.get(pending.request_id)["execution_state"] == "unknown"
    assert mgr2.claim_execution(pending.request_id) is False
    st2.close()


def test_restart_after_approval_without_claim_cannot_execute(tmp_path):
    mgr, st, clock = make(tmp_path)
    pending, _ = mgr.create("owner", OPS, "mc-main", "ban Bob", tier="T2")
    mgr.decide_mc(pending.request_id, "approve", "owner")
    st.close()
    st2 = StateStore(tmp_path / "mono-a.sqlite3")
    mgr2, st2, _ = make(tmp_path, state=st2, clock=clock)
    assert mgr2.claim_execution(pending.request_id) is False
    st2.close()


def test_concurrent_approve_reject_only_first_wins(tmp_path):
    for _ in range(10):
        mgr, st, _ = make(tmp_path / ("round" + str(id(object()))))
        pending, _ = mgr.create("owner", OPS, "mc-main", "ban Bob", tier="T2")
        results = []
        barrier = threading.Barrier(2)

        def run(action):
            barrier.wait()
            if action == "approve":
                results.append(("mc", mgr.decide_mc(pending.request_id, "approve", "owner").kind))
            else:
                results.append(("qq", mgr.verify_reply("ops-1", "ops-openid-owner", "ABCD1234", "owner").kind))

        t1 = threading.Thread(target=run, args=("approve",))
        t2 = threading.Thread(target=run, args=("reject",))
        t1.start(); t2.start(); t1.join(); t2.join()
        winners = [r for r in results if r[1] in {"approved", "consumed", "rejected"}]
        assert len(winners) == 1, results
        state = mgr.get(pending.request_id)["state"]
        if state == "rejected":
            assert mgr.claim_execution(pending.request_id) is False
        else:
            assert state in {"approved", "consumed"}
        st.close()


def test_dual_channel_delivers_when_one_side_fails(tmp_path):
    calls = []

    async def qq_send(adapter, user, text):
        calls.append(("qq", adapter, user))
        return False

    async def mc_send(pending, text):
        calls.append(("mc", pending.request_id))
        return True

    channel = DualApprovalChannel(
        QQPrivateApprovalChannel(qq_send), MCPrivateApprovalChannel(mc_send)
    )
    mgr, st, _ = make(tmp_path)
    pending, code = mgr.create("owner", OPS, "mc-main", "ban Bob", tier="T2")
    assert asyncio.run(channel.deliver(pending, code)) is True
    assert calls == [("qq", "ops-1", "ops-openid-owner"), ("mc", pending.request_id)]
    # both fail -> False, request not silently approved
    async def fail_qq(a, u, t): return False
    async def fail_mc(p, t): return False
    channel2 = DualApprovalChannel(QQPrivateApprovalChannel(fail_qq), MCPrivateApprovalChannel(fail_mc))
    assert asyncio.run(channel2.deliver(pending, code)) is False
    st.close()
