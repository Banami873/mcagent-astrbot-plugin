from mcagent.config import load_config
from mcagent.identity import IdentityService
from mcagent.privacy import Audience, ConsentStore, Item
from mcagent.state import StateStore
from tests.conftest import make_raw


def build(tmp_path):
    cfg = load_config(make_raw(
        bridge={"mapping": [], "ops_group_id": "group-1"}
    ), env={})
    identity = IdentityService(cfg, data_dir=tmp_path)
    state = StateStore(tmp_path / "mono-a.sqlite3")
    privacy = ConsentStore(state, identity)
    return identity, privacy


def items():
    return [
        Item(owner=("ops-1", "ops-openid-alex"), ref="alex:depart_time", text="晚上八点出发", public=False),
        Item(owner=("ops-1", "ops-openid-alex"), ref="alex:destination", text="去松林站", public=False),
        Item(owner=("ops-1", "ops-openid-bob"), ref="bob:secret", text="秘密基地", public=False),
        Item(owner=("ops-1", "ops-openid-alex"), ref="alex:public", text="今天在伐木", public=True),
    ]


def test_binding_alone_grants_nothing(tmp_path):
    identity, privacy = build(tmp_path)
    identity.self_bind("ops-1", "ops-openid-alex", "Alex")
    audience = Audience("qq_private", "ops-1:ops-openid-alex")
    visible = privacy.filter_items(items(), viewer=("ops-1", "ops-openid-alex"), audience=audience)
    assert [i.ref for i in visible] == ["alex:public"]


def test_grant_one_item_only_for_specified_audience(tmp_path):
    identity, privacy = build(tmp_path)
    owner = ("ops-1", "ops-openid-alex")
    identity.self_bind("ops-1", "ops-openid-alex", "Alex")
    audience = Audience("qq_group", "group-1")
    res = privacy.grant(owner=owner, item_ref="alex:depart_time", audience=audience, granter=owner)
    assert res.ok
    visible = privacy.filter_items(items(), viewer=owner, audience=audience)
    assert sorted(i.ref for i in visible) == ["alex:depart_time", "alex:public"]
    # destination and other items are not exposed
    assert "alex:destination" not in [i.ref for i in visible]
    # other audiences do not get the grant
    for other in [Audience("qq_group", "group-2"), Audience("mc_public", ""), Audience("qq_private", "ops-1:ops-openid-bob")]:
        got = privacy.filter_items(items(), viewer=owner, audience=other)
        assert sorted(i.ref for i in got) == ["alex:public"]
    # audience-scoped grant is visible to that audience (group-1), not beyond it
    got_bob = privacy.filter_items(items(), viewer=("ops-1", "ops-openid-bob"), audience=audience)
    assert sorted(i.ref for i in got_bob) == ["alex:depart_time", "alex:public"]
    got_bob_other = privacy.filter_items(items(), viewer=("ops-1", "ops-openid-bob"), audience=Audience("qq_group", "group-2"))
    assert sorted(i.ref for i in got_bob_other) == ["alex:public"]
    # revoked -> gone
    assert privacy.revoke(owner=owner, item_ref="alex:depart_time", audience=audience)
    assert [i.ref for i in privacy.filter_items(items(), viewer=owner, audience=audience)] == ["alex:public"]


def test_other_user_cannot_grant_and_unbound_cannot_grant(tmp_path):
    identity, privacy = build(tmp_path)
    owner = ("ops-1", "ops-openid-alex")
    other = ("ops-1", "ops-openid-bob")
    audience = Audience("qq_group", "group-1")
    # B tries to authorize A's item
    assert not privacy.grant(owner=owner, item_ref="alex:depart_time", audience=audience, granter=other).ok
    # A is not currently bound (no binding record) -> cannot grant either
    assert not privacy.grant(owner=owner, item_ref="alex:depart_time", audience=audience, granter=owner).ok
    assert len(privacy.grants(owner)) == 0
    # invalid audience fails closed
    identity.self_bind("ops-1", "ops-openid-alex", "Alex")
    for bad in [Audience("", ""), Audience("unknown", "x"), Audience("qq_group", "")]:
        assert not privacy.grant(owner=owner, item_ref="alex:depart_time", audience=bad, granter=owner).ok


def test_unbind_invalidates_and_rebind_does_not_restore(tmp_path):
    identity, privacy = build(tmp_path)
    owner = ("ops-1", "ops-openid-alex")
    audience = Audience("qq_group", "group-1")
    identity.self_bind("ops-1", "ops-openid-alex", "Alex")
    assert privacy.grant(owner=owner, item_ref="alex:depart_time", audience=audience, granter=owner).ok
    assert privacy.on_binding_changed(owner, still_bound=False) >= 0
    visible = privacy.filter_items(items(), viewer=owner, audience=audience)
    assert "alex:depart_time" not in [i.ref for i in visible]
    # rebind: old consent must not come back
    identity.self_bind("ops-1", "ops-openid-alex", "Alex")
    privacy.on_binding_changed(owner, still_bound=True)
    visible = privacy.filter_items(items(), viewer=owner, audience=audience)
    assert "alex:depart_time" not in [i.ref for i in visible]
    # explicit new grant works again
    assert privacy.grant(owner=owner, item_ref="alex:depart_time", audience=audience, granter=owner).ok
    assert "alex:depart_time" in [i.ref for i in privacy.filter_items(items(), viewer=owner, audience=audience)]


def test_mc_public_audience_includes_forwarded_group(tmp_path):
    identity, privacy = build(tmp_path)
    owner = ("ops-1", "ops-openid-alex")
    identity.self_bind("ops-1", "ops-openid-alex", "Alex")
    group_only = Audience("qq_group", "group-1")
    assert privacy.grant(owner=owner, item_ref="alex:depart_time", audience=group_only, granter=owner).ok
    # granting only to QQ group does not allow MC public chat (forwarded to group)
    mc_public = Audience("mc_public", "")
    assert "alex:depart_time" not in [i.ref for i in privacy.filter_items(items(), viewer=owner, audience=mc_public)]
    # granting MC public exposes to both audiences explicitly
    assert privacy.grant(owner=owner, item_ref="alex:destination", audience=mc_public, granter=owner).ok
    assert "alex:destination" in [i.ref for i in privacy.filter_items(items(), viewer=owner, audience=mc_public)]
    assert "alex:destination" not in [i.ref for i in privacy.filter_items(items(), viewer=owner, audience=group_only)]


def test_unknown_or_missing_audience_returns_public_only(tmp_path):
    identity, privacy = build(tmp_path)
    owner = ("ops-1", "ops-openid-alex")
    identity.self_bind("ops-1", "ops-openid-alex", "Alex")
    privacy.grant(owner=owner, item_ref="alex:depart_time", audience=Audience("mc_public", ""), granter=owner)
    for aud in [None, Audience("", ""), Audience("mystery", "x")]:
        got = privacy.filter_items(items(), viewer=owner, audience=aud)
        assert [i.ref for i in got] == ["alex:public"]
