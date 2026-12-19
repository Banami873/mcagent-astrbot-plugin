from mcagent.config import load_config
from mcagent.identity import IdentityService
from mcagent.ingress import handle_qq_bind, parse_bind_command
from tests.conftest import make_raw


def build(tmp_path):
    cfg = load_config(make_raw(), env={})
    return IdentityService(cfg, data_dir=tmp_path)


def test_parse_bind_command():
    assert parse_bind_command("/mc bind Bobby") == "Bobby"
    assert parse_bind_command("  /MC  BIND  Bobby ") == "Bobby"
    assert parse_bind_command("/mc bind") == ""
    assert parse_bind_command("/mc bind a b") == ""
    assert parse_bind_command("/mc unbind Bobby") is None
    assert parse_bind_command("hello") is None
    assert parse_bind_command("#mc bind Bobby") is None


def test_qq_group_bind_requires_no_other_end_and_keeps_old(tmp_path):
    identity = build(tmp_path)
    reply = handle_qq_bind(identity, "ops-1", "ops-openid-alex", "/mc bind Bobby")
    assert "Bobby" in reply
    assert set(identity.bindings_for("ops-1", "ops-openid-alex")) == {"Alex", "Bobby"}
    # repeat does not duplicate
    again = handle_qq_bind(identity, "ops-1", "ops-openid-alex", "/mc bind Bobby")
    assert "已绑定" in again
    assert identity.mapping_list().count({"adapter_id": "ops-1", "user_id": "ops-openid-alex", "mc_name": "Bobby"}) == 1


def test_qq_group_bind_conflict_does_not_reveal_other_qq(tmp_path):
    identity = build(tmp_path)
    reply = handle_qq_bind(identity, "ops-1", "ops-openid-new", "/mc bind Alex")
    assert "其他账号" in reply
    assert "ops-openid-alex" not in reply
    assert identity.bindings_for("ops-1", "ops-openid-new") == []


def test_qq_group_bind_invalid_args(tmp_path):
    identity = build(tmp_path)
    assert handle_qq_bind(identity, "ops-1", "ops-openid-alex", "/mc bind") == "用法：/mc bind <MC玩家名>"
    reply = handle_qq_bind(identity, "ops-1", "ops-openid-alex", "/mc bind bad_name!")
    assert reply and ("绑定失败" in reply or "用法" in reply)
    assert identity.bindings_for("ops-1", "ops-openid-alex") == ["Alex"]
