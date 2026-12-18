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
