import pytest

from mcagent.config import ConfigError, load_config
from tests.conftest import TOKEN, make_raw


def test_defaults_and_env_token():
    raw = make_raw()
    raw["link"]["token"] = ""
    cfg = load_config(raw, env={"MCAGENT_TOKEN": TOKEN})
    assert cfg.link.token == TOKEN
    assert cfg.link.port == 18765
    assert cfg.link.path == "/mcagent"
    assert cfg.approval.ttl_seconds == 60
    assert cfg.approval.code_length == 8
    assert cfg.approval.max_attempts == 3
    assert cfg.approval.ai_unavailable_action == "need_approval"
    assert cfg.adapters.llm == ["llm-1"]
    assert cfg.adapters.ops == ["ops-1"]
    assert cfg.features.bridge is True
    assert cfg.is_loopback()


def test_remote_bind_requires_tls():
    raw = make_raw(link={"host": "0.0.0.0", "port": 18765, "path": "/mcagent", "token": TOKEN})
    with pytest.raises(ConfigError, match="TLS"):
        load_config(raw, env={})


def test_remote_bind_requires_long_token():
    raw = make_raw(
        link={
            "host": "0.0.0.0",
            "port": 18765,
            "path": "/mcagent",
            "token": "short",
            "tls": {"enabled": True, "cert_file": "cert.pem", "key_file": "key.pem"},
        }
    )
    with pytest.raises(ConfigError, match="32"):
        load_config(raw, env={})


def test_remote_bind_with_tls_and_long_token_ok():
    raw = make_raw(
        link={
            "host": "0.0.0.0",
            "port": 18765,
            "path": "/mcagent",
            "token": TOKEN,
            "tls": {"enabled": True, "cert_file": "cert.pem", "key_file": "key.pem"},
        }
    )
    cfg = load_config(raw, env={})
    assert cfg.tls.enabled is True
    assert not cfg.is_loopback()


def test_remote_plaintext_requires_explicit_unsafe_flag():
    raw = make_raw(
        link={"host": "0.0.0.0", "port": 18765, "path": "/mcagent", "token": TOKEN},
        security={"unsafe_allow_plaintext_remote": True},
    )
    cfg = load_config(raw, env={})
    assert cfg.security.unsafe_allow_plaintext_remote is True


def test_adapter_overlap_allowed_for_chat_plus_approval():
    # mono 聊天的 QQ 实例可以同时接收服主审批回复
    raw = make_raw(adapters={"llm": ["a"], "ops": ["a"]})
    cfg = load_config(raw, env={})
    assert cfg.adapters.llm == ["a"]
    assert cfg.adapters.ops == ["a"]


def test_unknown_adapter_policy_must_be_drop():
    raw = make_raw(adapters={"llm": [], "ops": [], "unknown_adapter": "llm"})
    with pytest.raises(ConfigError, match="drop"):
        load_config(raw, env={})


def test_bad_bounds_rejected():
    raw = make_raw(approval={"ttl_seconds": 5})
    with pytest.raises(ConfigError):
        load_config(raw, env={})
    raw = make_raw(approval={"code_length": 4})
    with pytest.raises(ConfigError):
        load_config(raw, env={})
    raw = make_raw(approval={"ai_unavailable_action": "allow"})
    with pytest.raises(ConfigError):
        load_config(raw, env={})
    raw = make_raw(link={"host": "127.0.0.1", "port": 18765, "path": "mcagent", "token": TOKEN})
    with pytest.raises(ConfigError):
        load_config(raw, env={})


def test_admins_and_mapping_parsed():
    cfg = load_config(make_raw(), env={})
    assert len(cfg.admins) == 1
    assert cfg.admins[0].name == "owner"
    assert cfg.admins[0].identities[1] == {"adapter_id": "ops-1", "user_id": "ops-openid-owner"}
    assert cfg.bridge.mapping[0]["mc_name"] == "Alex"


def test_admins_json_string_supported():
    raw = make_raw()
    raw["admins"] = (
        '[{"name":"owner","mc_name":"Steve","identities":'
        '[{"adapter_id":"ops-1","user_id":"u1"}]}]'
    )
    cfg = load_config(raw, env={})
    assert cfg.admins[0].identities == [{"adapter_id": "ops-1", "user_id": "u1"}]


def test_owner_name_loaded():
    cfg = load_config(make_raw(owner_name="owner"), env={})
    assert cfg.owner_name == "owner"
    assert load_config(make_raw(), env={}).owner_name == ""


def test_owner_name_must_be_configured_admin():
    with pytest.raises(ConfigError, match="owner_name"):
        load_config(make_raw(owner_name="ghost"), env={})


def test_conf_schema_defaults_load():
    import json
    from pathlib import Path

    schema_path = Path(__file__).resolve().parents[1] / "_conf_schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))

    def collect(node):
        out = {}
        for key, spec in node.items():
            if not isinstance(spec, dict) or "type" not in spec:
                continue
            if spec["type"] == "object" and isinstance(spec.get("items"), dict):
                out[key] = collect(spec["items"])
            elif "default" in spec:
                out[key] = spec["default"]
        return out

    raw = collect(schema)
    cfg = load_config(raw, env={})
    assert cfg.link.port == 18765
    assert cfg.adapters.llm == ["default"]
    assert cfg.adapters.ops == ["QQ_NapCat"]
    assert cfg.bridge.mapping == []
    assert cfg.admins == []


def test_link_mode_default_client_and_validation():
    cfg = load_config(make_raw(), env={})
    assert cfg.link.mode == "client"
    assert cfg.link.connect_timeout_seconds == 10
    assert cfg.link.reconnect_max_seconds == 30

    raw = make_raw()
    raw["link"]["mode"] = "weird"
    with pytest.raises(ConfigError, match="link.mode"):
        load_config(raw, env={})

    # client 模式用 wss 不需要 cert_file/key_file
    raw = make_raw(link={"host": "k1.minekuai.com", "port": 20467, "path": "/mcagent", "token": TOKEN,
                         "tls": {"enabled": True, "ca_cert_path": "ca.pem"}})
    cfg = load_config(raw, env={})
    assert cfg.link.mode == "client" and cfg.tls.enabled and not cfg.is_loopback()

    # client 模式明文远程需要显式危险开关
    raw = make_raw(link={"host": "k1.minekuai.com", "port": 20467, "path": "/mcagent", "token": TOKEN})
    with pytest.raises(ConfigError, match="TLS"):
        load_config(raw, env={})

    # server 模式启用 TLS 必须给证书
    raw = make_raw(link={"mode": "server", "host": "0.0.0.0", "port": 18765, "path": "/mcagent",
                         "token": TOKEN, "tls": {"enabled": True}})
    with pytest.raises(ConfigError, match="cert_file"):
        load_config(raw, env={})


def test_places_parse_registered_public_places():
    from mcagent.config import _parse_places
    from mcagent.config import ConfigError
    import pytest

    parsed = _parse_places([
        {"name": "松林站", "x": 32, "y": 111, "z": 0, "open_doors": [[30, 111, 0], "31,111,0"]},
    ])
    assert parsed == [{
        "name": "松林站", "x": 32.0, "y": 111.0, "z": 0.0,
        "range": 2, "stay_seconds": 10.0, "open_doors": [[30, 111, 0], [31, 111, 0]],
    }]
    assert _parse_places(None) == []
    with pytest.raises(ConfigError):
        _parse_places([{"name": "", "x": 1, "y": 2, "z": 3}])
    with pytest.raises(ConfigError):
        _parse_places([{"name": "a", "x": 1, "y": 2, "z": 3}, {"name": "a", "x": 4, "y": 5, "z": 6}])
    with pytest.raises(ConfigError):
        _parse_places([{"name": "b", "x": "bad", "y": 2, "z": 3}])
    with pytest.raises(ConfigError):
        _parse_places([{"name": "c", "x": 1, "y": 2, "z": 3, "open_doors": [[1, 2]]}])
