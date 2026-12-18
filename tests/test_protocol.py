import pytest

from mcagent import protocol as P


def test_envelopes():
    req = P.make_request("status.get", {}, "1")
    assert req["jsonrpc"] == "2.0" and req["id"] == "1" and req["method"] == "status.get"
    res = P.make_result("1", {"ok": True})
    assert res["result"] == {"ok": True}
    err = P.make_error("1", P.ERR_DENIED_BY_GUARD, "denied", {"reason": "T3"})
    assert err["error"]["code"] == P.ERR_DENIED_BY_GUARD
    assert err["error"]["data"] == {"reason": "T3"}
    ev = P.make_event("chat", 7, {"player_name": "Steve"}, ts=123)
    assert ev["method"] == "event" and ev["params"]["event_id"] == 7 and ev["params"]["ts"] == 123


def test_parse_envelope_ok_and_errors():
    env = P.parse_envelope('{"jsonrpc":"2.0","id":"1","method":"hello","params":{}}')
    assert env.is_request and not env.is_event
    with pytest.raises(P.ProtocolError) as ei:
        P.parse_envelope("not json")
    assert ei.value.code == P.ERR_PARSE
    with pytest.raises(P.ProtocolError) as ei:
        P.parse_envelope('{"id":"1"}')
    assert ei.value.code == P.ERR_INVALID_REQUEST
    with pytest.raises(P.ProtocolError):
        P.parse_envelope(b"\xff\xfe")


def test_capability_negotiation_keeps_lower_version_and_unknown():
    out = P.negotiate_capabilities(
        ["status.get@2", "players.list@1", "bogus.method@1", "event.chat@1", "badformat"],
        ["status.get@1", "players.list@3", "event.chat@1"],
    )
    assert out == ["status.get@1", "players.list@1", "event.chat@1"]
    assert P.has_capability(out, "status.get")
    assert not P.has_capability(out, "bogus.method")


def test_protocol_fixtures():
    import json
    from pathlib import Path

    from mcagent.protocol import (
        ProtocolError,
        negotiate_capabilities,
        parse_envelope,
    )

    root = Path(__file__).resolve().parents[1]
    data = json.loads((root / "protocol" / "fixtures" / "envelopes.json").read_text(encoding="utf-8"))
    for case in data["envelopes"]:
        env = parse_envelope(case["raw"])
        if case["kind"] == "request":
            assert env.is_request and env.raw["method"] == case["method"]
        elif case["kind"] == "response":
            assert env.is_response
        else:
            assert env.is_event
    for case in data["invalid"]:
        try:
            parse_envelope(case["raw"])
        except ProtocolError as exc:
            assert exc.code == case["code"], case["name"]
        else:
            raise AssertionError(f"expected ProtocolError for {case['name']}")
    caps = data["capabilities"]
    assert negotiate_capabilities(caps["offered"], caps["supported"]) == caps["negotiated"]
