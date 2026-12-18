import asyncio
import ssl
import subprocess
from pathlib import Path

import pytest
from websockets.exceptions import ConnectionClosed, InvalidStatus

from mcagent.config import load_config
from mcagent.link.client import LinkClient
from mcagent.link.server import LinkRemoteError, LinkServer, LinkTimeout
from tests.conftest import TOKEN, make_raw


def cfg_for(**link_overrides):
    raw = make_raw()
    raw["link"].update({"port": 0, **link_overrides})
    return load_config(raw, env={})


async def start_server(tmp_path, security=None, **link_overrides):
    raw = make_raw()
    raw["link"].update({"port": 0, **link_overrides})
    if security:
        raw["security"] = security
    cfg = load_config(raw, env={})
    events = []

    async def on_event(event, data):
        events.append((event, data))

    srv = LinkServer(cfg, on_event=on_event)
    await srv.start()
    return srv, events


def ws_uri(srv, path="/mcagent", scheme="ws"):
    return f"{scheme}://127.0.0.1:{srv.port}{path}"


async def test_hello_negotiation_request_and_events(tmp_path):
    srv, events = await start_server(tmp_path)
    client = LinkClient(ws_uri(srv), TOKEN)
    await client.connect()
    try:
        resp = await client.hello(
            "mc-main",
            capabilities=["status.get@1", "players.list@2", "event.chat@1", "bogus.method@1"],
        )
        result = resp["result"]
        assert result["server_id"] == "mc-main"
        assert result["protocol"] == "1.0"
        assert set(result["capabilities"]) == {"status.get@1", "players.list@1", "event.chat@1"}
        assert result["policy"]["write_retry"] is False
        assert srv.is_connected() and srv.status()["node_id"] == "mc-main"

        client.request_handler = lambda method, params: {"ok": True, "echo": params}
        out = await srv.request("status.get", {"x": 1})
        assert out == {"ok": True, "echo": {"x": 1}}
        assert client.received_requests[-1] == ("status.get", {"x": 1})

        await client.send_event("chat", 1, {"player_name": "Steve", "message": "hi", "is_bot": False})
        await asyncio.sleep(0.1)
        assert events == [("chat", {"player_name": "Steve", "message": "hi", "is_bot": False})]

        # duplicate event id is ignored
        await client.send_event("chat", 1, {"player_name": "Steve", "message": "dup", "is_bot": False})
        await asyncio.sleep(0.1)
        assert len(events) == 1

        # gap is counted and event still delivered
        await client.send_event("chat", 3, {"player_name": "Steve", "message": "gap", "is_bot": False})
        await asyncio.sleep(0.1)
        assert len(events) == 2 and srv.session.event_gaps == 1
    finally:
        await client.close()
        await srv.stop()


async def test_wrong_token_rejected_401(tmp_path):
    srv, _ = await start_server(tmp_path)
    client = LinkClient(ws_uri(srv), "wrong-token")
    try:
        with pytest.raises(InvalidStatus) as ei:
            await client.connect()
        assert ei.value.response.status_code == 401
    finally:
        await srv.stop()


async def test_wrong_path_404(tmp_path):
    srv, _ = await start_server(tmp_path)
    client = LinkClient(ws_uri(srv, path="/other"), TOKEN)
    try:
        with pytest.raises(InvalidStatus) as ei:
            await client.connect()
        assert ei.value.response.status_code == 404
    finally:
        await srv.stop()


async def test_auth_failure_cooldown(tmp_path):
    srv, _ = await start_server(tmp_path, security={"auth_fail_limit": 2, "auth_fail_cooldown_seconds": 1})
    try:
        for _ in range(2):
            bad = LinkClient(ws_uri(srv), "nope")
            with pytest.raises(InvalidStatus) as ei:
                await bad.connect()
            assert ei.value.response.status_code == 401
        # even the right token is blocked during cooldown
        good = LinkClient(ws_uri(srv), TOKEN)
        with pytest.raises(InvalidStatus) as ei:
            await good.connect()
        assert ei.value.response.status_code == 429
        await asyncio.sleep(1.1)
        good = LinkClient(ws_uri(srv), TOKEN)
        await good.connect()
        resp = await good.hello("n1")
        assert resp["result"]["server_id"] == "n1"
        await good.close()
    finally:
        await srv.stop()


async def test_ip_allowlist(tmp_path):
    srv, _ = await start_server(tmp_path, security={"allowed_ips": ["10.0.0.0/8"]})
    client = LinkClient(ws_uri(srv), TOKEN)
    try:
        with pytest.raises(InvalidStatus) as ei:
            await client.connect()
        assert ei.value.response.status_code == 403
    finally:
        await srv.stop()


async def test_protocol_version_mismatch(tmp_path):
    srv, _ = await start_server(tmp_path)
    client = LinkClient(ws_uri(srv), TOKEN)
    await client.connect()
    try:
        resp = await client.hello("n1", protocol="2.0")
        assert resp["error"]["code"] == -32001
        await asyncio.sleep(0.1)
        assert client._reader.done()
        assert not srv.is_connected()
    finally:
        await client.close()
        await srv.stop()


async def test_same_node_replaces_old_connection(tmp_path):
    srv, _ = await start_server(tmp_path)
    c1 = LinkClient(ws_uri(srv), TOKEN)
    await c1.connect()
    await c1.hello("n1")
    c1.request_handler = lambda m, p: {"from": "c1"}

    c2 = LinkClient(ws_uri(srv), TOKEN)
    await c2.connect()
    resp = await c2.hello("n1")
    assert "result" in resp
    c2.request_handler = lambda m, p: {"from": "c2"}
    try:
        for _ in range(20):
            if c1._reader.done():
                break
            await asyncio.sleep(0.05)
        assert c1._reader.done()
        out = await srv.request("status.get", {})
        assert out == {"from": "c2"}
    finally:
        await c1.close()
        await c2.close()
        await srv.stop()


async def test_different_node_rejected_busy(tmp_path):
    srv, _ = await start_server(tmp_path)
    c1 = LinkClient(ws_uri(srv), TOKEN)
    await c1.connect()
    await c1.hello("n1")
    c2 = LinkClient(ws_uri(srv), TOKEN)
    await c2.connect()
    try:
        resp = await c2.hello("n2")
        assert resp["error"]["code"] == -32006
        assert srv.status()["node_id"] == "n1"
    finally:
        await c1.close()
        await c2.close()
        await srv.stop()


async def test_request_timeout_and_remote_error(tmp_path):
    srv, _ = await start_server(tmp_path)
    client = LinkClient(ws_uri(srv), TOKEN)
    await client.connect()
    await client.hello("n1")

    async def slow(method, params):
        await asyncio.sleep(1.0)
        return {"late": True}

    client.request_handler = slow
    try:
        with pytest.raises(LinkTimeout):
            await srv.request("status.get", {}, timeout=0.15)

        class Denied(Exception):
            code = -32005

        def deny(method, params):
            raise Denied("tier T3")

        client.request_handler = deny
        with pytest.raises(LinkRemoteError) as ei:
            await srv.request("command.exec", {"command": "stop"}, timeout=1.0)
        assert ei.value.code == -32005
    finally:
        await client.close()
        await srv.stop()


async def test_not_connected(tmp_path):
    srv, _ = await start_server(tmp_path)
    try:
        with pytest.raises(Exception) as ei:
            await srv.request("status.get", {})
        assert "not connected" in str(ei.value).lower()
    finally:
        await srv.stop()


def _make_cert(tmp_path: Path):
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-keyout", str(key),
            "-out", str(cert), "-days", "1", "-nodes", "-subj", "/CN=localhost",
            "-addext", "subjectAltName=IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )
    return cert, key


async def test_tls_wss_handshake(tmp_path):
    cert, key = _make_cert(tmp_path)
    raw = make_raw()
    raw["link"].update(
        {
            "port": 0,
            "tls": {"enabled": True, "cert_file": str(cert), "key_file": str(key)},
        }
    )
    cfg = load_config(raw, env={})
    srv = LinkServer(cfg)
    await srv.start()
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    client = LinkClient(ws_uri(srv, scheme="wss"), TOKEN, ssl_context=ctx)
    try:
        await client.connect()
        resp = await client.hello("tls-node")
        assert resp["result"]["server_id"] == "tls-node"
        assert srv.is_connected()
    finally:
        await client.close()
        await srv.stop()


async def test_oversized_frame_closes_connection(tmp_path):
    srv, _ = await start_server(tmp_path, max_frame_bytes=2048)
    client = LinkClient(ws_uri(srv), TOKEN, max_size=1024 * 1024)
    await client.connect()
    await client.hello("n1")
    try:
        await client.ws.send("x" * 5000)
        for _ in range(20):
            if client._reader.done():
                break
            await asyncio.sleep(0.05)
        assert client._reader.done()
        assert not srv.is_connected()
    finally:
        await client.close()
        await srv.stop()
