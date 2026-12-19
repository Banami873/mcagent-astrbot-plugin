from mcagent.config import load_config
from mcagent.identity import IdentityService
from tests.conftest import make_raw


def make_service(tmp_path=None):
    cfg = load_config(make_raw(), env={})
    return IdentityService(cfg, data_dir=tmp_path)


def test_roles_resolved_by_adapter_and_user():
    svc = make_service()
    admin = svc.resolve("llm-1", "llm-openid-owner", "群主")
    assert admin.role == "admin" and admin.mc_name == "Steve" and admin.name == "owner"
    ops_admin = svc.resolve("ops-1", "ops-openid-owner")
    assert ops_admin.role == "admin" and ops_admin.name == "owner"
    member = svc.resolve("ops-1", "ops-openid-alex", "Alex")
    assert member.role == "member" and member.mc_name == "Alex"
    # same user id under another adapter is NOT the member (openid is per-appid)
    assert svc.resolve("llm-1", "ops-openid-alex").role == "unmapped"
    assert svc.resolve("unknown-adapter", "ops-openid-alex").role == "unmapped"


def test_ops_identity_lookup():
    svc = make_service()
    assert svc.ops_identity("owner") == ("ops-1", "ops-openid-owner")
    assert svc.ops_identity("nobody") is None


def test_unknown_user_pending_and_mapping(tmp_path):
    svc = make_service(tmp_path)
    entry = svc.note_unknown("ops-1", "openid-new", "新人", "大家好")
    assert entry is not None and entry["nickname"] == "新人" and entry["count"] == 1
    assert len(svc.pending_list()) == 1
    # admins/members are not recorded as pending
    assert svc.note_unknown("ops-1", "ops-openid-alex", "Alex", "hi") is None
    svc.map_user("ops-1", "openid-new", "Bob")
    assert svc.pending_list() == []
    actor = svc.resolve("ops-1", "openid-new", "新人")
    assert actor.role == "member" and actor.mc_name == "Bob"

    # persistence: a fresh service sees the overlay mapping
    cfg = load_config(make_raw(), env={})
    svc2 = IdentityService(cfg, data_dir=tmp_path)
    assert svc2.resolve("ops-1", "openid-new").mc_name == "Bob"


def test_two_adapter_identities_are_distinct_entries(tmp_path):
    svc = make_service(tmp_path)
    svc.map_user("ops-1", "openid-x-ops", "Carol")
    svc.map_user("llm-1", "openid-x-llm", "Carol")
    assert len(svc.mapping_list()) == 3  # Alex + 2 Carol entries


def test_resolve_any_matches_rewritten_sender_id_candidates():
    """unified_id may rewrite sender.user_id to a uid while the raw openid is a
    separate candidate (raw_sender / private UMO session)."""
    svc = make_service()
    # raw openid first, rewritten uid second -> admin still matches by raw id
    actor = svc.resolve_any("llm-1", ["llm-openid-owner", "owner-uid"], "群主")
    assert actor.role == "admin" and actor.name == "owner"
    assert actor.user_id == "llm-openid-owner"
    # rewritten uid first, raw openid second -> admin matches by uid
    actor = svc.resolve_any("llm-1", ["owner-uid", "llm-openid-owner"], "群主")
    assert actor.role == "admin" and actor.user_id == "llm-openid-owner"
    # member mapping also resolves via any candidate
    member = svc.resolve_any("ops-1", ["alex-uid", "ops-openid-alex"], "Alex")
    assert member.role == "member" and member.mc_name == "Alex" and member.user_id == "ops-openid-alex"
    # no candidate matches -> unmapped keeps the first candidate as canonical id
    stranger = svc.resolve_any("llm-1", ["uid-stranger", "raw-openid-stranger"], "路人")
    assert stranger.role == "unmapped" and stranger.user_id == "uid-stranger"
