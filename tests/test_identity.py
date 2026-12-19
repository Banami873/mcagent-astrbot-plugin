from mcagent.config import load_config
from mcagent.identity import IdentityService
from tests.conftest import make_raw


def make_service(tmp_path=None, unified_api=None, raw=None):
    cfg = load_config(raw or make_raw(), env={})
    return IdentityService(cfg, data_dir=tmp_path, unified_api=unified_api)


class FakeUnifiedApi:
    """Minimal stand-in for mcagent.unified_id.UnifiedIdApi."""

    def __init__(self, aliases=None, reverse=None, loaded=True):
        self.aliases = aliases or {}
        self.reverse = reverse or {}
        self.loaded = loaded

    def is_loaded(self):
        return self.loaded

    def to_uid(self, platform_id, session_id, raw_id, extra_ids=(), nickname=""):
        for candidate in (raw_id, session_id, *extra_ids):
            if str(candidate) in self.aliases:
                return self.aliases[str(candidate)]
        return None

    def to_raw(self, uid, platform_id=None, session_id=None):
        return self.reverse.get((uid, platform_id))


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


def test_mc_actor_must_match_configured_admin_and_owner():
    svc = make_service()
    assert svc.admin_for_mc_actor("Steve").name == "owner"
    assert svc.admin_for_mc_actor("owner").name == "owner"
    assert svc.admin_for_mc_actor("Mono_official") is None
    assert svc.canonical_admin_name("Mono_official") == ""
    assert svc.is_owner("Steve") is False  # owner_name 未配置

    cfg = load_config(make_raw(owner_name="owner"), env={})
    svc2 = IdentityService(cfg, data_dir=None)
    assert svc2.canonical_admin_name("Steve") == "owner"
    assert svc2.is_owner("Steve") is True
    assert svc2.is_owner("owner") is True
    assert svc2.is_owner("Mono_official") is False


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


# --- G02c / G02d: multi-role binding, conflict, unbind, online selection ---

def test_self_bind_adds_second_role_without_overwriting(tmp_path):
    svc = make_service(tmp_path)
    res = svc.self_bind("ops-1", "ops-openid-alex", "Bobby")
    assert res.kind == "created"
    assert set(svc.bindings_for("ops-1", "ops-openid-alex")) == {"Alex", "Bobby"}
    # A and B each have one association; repeated submit adds nothing
    before = len(svc.mapping_list())
    again = svc.self_bind("ops-1", "ops-openid-alex", "Bobby")
    assert again.kind == "exists"
    assert len(svc.mapping_list()) == before
    # survives restart
    cfg = load_config(make_raw(), env={})
    svc2 = IdentityService(cfg, data_dir=tmp_path)
    assert set(svc2.bindings_for("ops-1", "ops-openid-alex")) == {"Alex", "Bobby"}


def test_self_bind_conflict_with_other_qq_rejected_without_leaking(tmp_path):
    svc = make_service(tmp_path)
    # Alex is already bound to ops-openid-alex
    res = svc.self_bind("ops-1", "ops-openid-new", "Alex")
    assert res.kind == "conflict"
    assert "ops-openid-alex" not in res.message
    assert svc.bindings_for("ops-1", "ops-openid-new") == []
    assert svc.bindings_for("ops-1", "ops-openid-alex") == ["Alex"]


def test_self_bind_validation(tmp_path):
    svc = make_service(tmp_path)
    for bad in ["", "  ", "bad name", "a" * 17, "Steve!", "中文"]:
        res = svc.self_bind("ops-1", "ops-openid-alex", bad)
        assert res.kind == "invalid", bad
    assert svc.bindings_for("ops-1", "ops-openid-alex") == ["Alex"]


def test_unbind_one_role_keeps_others_and_blocks_private_reuse(tmp_path):
    svc = make_service(tmp_path)
    svc.self_bind("ops-1", "ops-openid-alex", "Bobby")
    assert svc.unbind("ops-1", "ops-openid-alex", "Bobby") is True
    assert svc.bindings_for("ops-1", "ops-openid-alex") == ["Alex"]
    assert svc.unbind("ops-1", "ops-openid-alex", "Bobby") is False
    # unbind last role
    assert svc.unbind("ops-1", "ops-openid-alex", "Alex") is True
    actor = svc.resolve("ops-1", "ops-openid-alex", "Alex")
    assert actor.role == "unmapped" and not actor.mc_name
    # restart keeps removal
    svc2 = IdentityService(load_config(make_raw(), env={}), data_dir=tmp_path)
    assert svc2.resolve("ops-1", "ops-openid-alex").role == "unmapped"


def test_legacy_single_value_overlay_is_migrated_as_collection(tmp_path):
    import json
    (tmp_path / "mapping_overlay.json").write_text(
        json.dumps({"mapping": [{"adapter_id": "ops-1", "user_id": "ops-openid-alex", "mc_name": "Alex"}]}),
        encoding="utf-8",
    )
    svc = make_service(tmp_path)
    assert svc.bindings_for("ops-1", "ops-openid-alex") == ["Alex"]
    svc.self_bind("ops-1", "ops-openid-alex", "Bobby")
    saved = json.loads((tmp_path / "mapping_overlay.json").read_text(encoding="utf-8"))
    entry = [e for e in saved["mapping"] if e["adapter_id"] == "ops-1" and e["user_id"] == "ops-openid-alex"][0]
    assert set(entry["mc_names"]) == {"Alex", "Bobby"}


def test_online_selection_unique_online_only(tmp_path):
    svc = make_service(tmp_path)
    svc.self_bind("ops-1", "ops-openid-alex", "Bobby")
    # unknown state until roster synced
    assert svc.select_for_operation("ops-1", "ops-openid-alex").kind == "unknown"
    assert svc.select_for_chat("ops-1", "ops-openid-alex").kind == "unknown"

    svc.sync_online(["Bobby"])
    op = svc.select_for_operation("ops-1", "ops-openid-alex")
    assert op.kind == "online" and op.mc_name == "Bobby"
    chat = svc.select_for_chat("ops-1", "ops-openid-alex")
    assert chat.kind == "online" and chat.mc_name == "Bobby"

    # switch character: both online -> no operation target, no guessing
    svc.sync_online(["Bobby", "Alex"])
    assert svc.select_for_operation("ops-1", "ops-openid-alex").kind == "multiple_online"
    assert svc.select_for_chat("ops-1", "ops-openid-alex").kind == "multiple_online"


def test_offline_signature_uses_last_login_only_for_chat(tmp_path):
    svc = make_service(tmp_path)
    svc.self_bind("ops-1", "ops-openid-alex", "Bobby")
    svc.on_player_join("Bobby", ts=100.0)
    svc.on_player_leave("Bobby")
    svc.on_player_join("Alex", ts=200.0)
    svc.on_player_leave("Alex")
    svc.sync_online([])
    chat = svc.select_for_chat("ops-1", "ops-openid-alex")
    assert chat.kind == "offline" and chat.mc_name == "Alex"
    # offline is never an operation target
    assert svc.select_for_operation("ops-1", "ops-openid-alex").kind == "offline"
    # B logs in and leaves again -> most recent is B
    svc.on_player_join("Bobby", ts=300.0)
    svc.on_player_leave("Bobby")
    assert svc.select_for_chat("ops-1", "ops-openid-alex").mc_name == "Bobby"
    # unbind B -> back to A
    svc.unbind("ops-1", "ops-openid-alex", "Bobby")
    assert svc.select_for_chat("ops-1", "ops-openid-alex").mc_name == "Alex"
    # last login survives restart
    svc2 = IdentityService(load_config(make_raw(), env={}), data_dir=tmp_path)
    svc2.sync_online([])
    assert svc2.select_for_chat("ops-1", "ops-openid-alex").kind == "offline"
    assert svc2.select_for_chat("ops-1", "ops-openid-alex").mc_name == "Alex"
    # no last-login record -> no guessed signature
    svc3 = IdentityService(load_config(make_raw(), env={}), data_dir=None)
    assert svc3.select_for_chat("ops-1", "ops-openid-alex").mc_name == ""


# --- G02c/G02d: unified_id canonical QQ identity across group and game bind ---

def test_unified_uid_links_game_bind_and_group_bind(tmp_path):
    fake = FakeUnifiedApi(
        aliases={"3851885636": "Xiaohei", "openid-x": "Xiaohei", "Xiaohei": "Xiaohei"}
    )
    svc = make_service(tmp_path, unified_api=fake)

    # MC 内 /mc bind <数字QQ>：按 unified uid 落到 ops 适配器
    first = svc.self_bind_from_mc("3851885636", "Bobby")
    assert first.kind == "created"
    assert svc.bindings_for("ops-1", "Xiaohei") == ["Bobby"]

    # QQ 群 /mc bind：同一 uid 复用同一条记录，不产生第二条关联
    second = svc.self_bind_candidates("ops-1", ["openid-x", "Xiaohei"], "Bobby2", unified_uid="Xiaohei")
    assert second.kind == "created"
    assert svc.bindings_for("ops-1", "Xiaohei") == ["Bobby", "Bobby2"]
    assert len(svc.mapping_list()) == 3  # 配置里的 Alex + Bobby + Bobby2
    # repeated submit adds nothing
    again = svc.self_bind_candidates("ops-1", ["openid-x", "Xiaohei"], "Bobby", unified_uid="Xiaohei")
    assert again.kind == "exists"
    assert len(svc.mapping_list()) == 3

    # 群消息经候选 id 解析到同一身份
    actor = svc.resolve_any("ops-1", ["openid-x", "Xiaohei"], unified_uid="Xiaohei")
    assert actor.role == "member"
    assert set(actor.mc_names) == {"Bobby", "Bobby2"}

    # restart: mapping + unified key index both persist
    svc2 = make_service(tmp_path, unified_api=fake)
    assert set(svc2.bindings_for("ops-1", "Xiaohei")) == {"Bobby", "Bobby2"}
    third = svc2.self_bind_from_mc("3851885636", "Bobby3")
    assert third.kind == "created"
    assert set(svc2.bindings_for("ops-1", "Xiaohei")) == {"Bobby", "Bobby2", "Bobby3"}


def test_game_bind_reuses_recorded_unmapped_key_for_group_bind(tmp_path):
    fake = FakeUnifiedApi(aliases={"3851885636": "Xiaohei", "openid-x": "Xiaohei"})
    svc = make_service(tmp_path, unified_api=fake)
    # 未绑定用户先在群里说过话：记住 uid -> 原始 openid key
    actor = svc.resolve_any("ops-1", ["openid-x", "Xiaohei"], unified_uid="Xiaohei")
    assert actor.role == "unmapped"
    assert svc.resolve_qq_key("3851885636") == ("ops-1", "openid-x")
    # 之后无论从游戏还是群内绑定，都落在同一条 key 上
    assert svc.self_bind_candidates("ops-1", ["openid-x", "Xiaohei"], "Bobby", unified_uid="Xiaohei").kind == "created"
    assert svc.self_bind_from_mc("3851885636", "Bobby2").kind == "created"
    assert svc.bindings_for("ops-1", "openid-x") == ["Bobby", "Bobby2"]


def test_game_bind_reuses_existing_legacy_mapping_on_other_adapter(tmp_path):
    raw = make_raw(
        adapters={"llm": ["llm-1"], "ops": ["ops-1"]},
        bridge={"mapping": [{"adapter_id": "llm-1", "user_id": "openid-x", "mc_name": "Alex"}]},
    )
    fake = FakeUnifiedApi(
        aliases={"3851885636": "Xiaohei", "openid-x": "Xiaohei", "Xiaohei": "Xiaohei"},
        reverse={("Xiaohei", "llm-1"): "openid-x"},
    )
    svc = make_service(tmp_path, unified_api=fake, raw=raw)
    # existing single-role association on the llm adapter stays authoritative
    svc.resolve_any("llm-1", ["openid-x", "Xiaohei"], unified_uid="Xiaohei")
    out = svc.self_bind_from_mc("3851885636", "Bobby")
    assert out.kind == "created"
    assert svc.bindings_for("llm-1", "openid-x") == ["Alex", "Bobby"]
    assert svc.bindings_for("ops-1", "Xiaohei") == []


def test_game_bind_falls_back_to_numeric_id_without_unified_id(tmp_path):
    fake = FakeUnifiedApi(loaded=False)
    svc = make_service(tmp_path, unified_api=fake)
    out = svc.self_bind_from_mc("3851885636", "Bobby")
    assert out.kind == "created"
    assert svc.bindings_for("ops-1", "3851885636") == ["Bobby"]
    assert svc.resolve("ops-1", "3851885636").role == "member"


def test_self_bind_conflict_across_adapters_keeps_owner(tmp_path):
    svc = make_service(tmp_path)
    res = svc.self_bind("llm-1", "llm-openid-new", "Alex")
    assert res.kind == "conflict"
    assert svc.bindings_for("llm-1", "llm-openid-new") == []
    assert svc.bindings_for("ops-1", "ops-openid-alex") == ["Alex"]


def test_resolve_prefers_unique_online_bound_role(tmp_path):
    svc = make_service(tmp_path)
    svc.self_bind("ops-1", "ops-openid-alex", "Bobby")
    svc.sync_online(["Bobby"])
    actor = svc.resolve("ops-1", "ops-openid-alex")
    assert actor.mc_name == "Bobby"
    assert set(actor.mc_names) == {"Alex", "Bobby"}
    assert svc.select_for_names(actor.mc_names).kind == "online"
    assert svc.select_for_names(actor.mc_names).mc_name == "Bobby"
    # both online: no auto-picked operation target
    svc.sync_online(["Alex", "Bobby"])
    assert svc.select_for_names(actor.mc_names).kind == "multiple_online"
    assert svc.select_for_operation("ops-1", "ops-openid-alex").kind == "multiple_online"
