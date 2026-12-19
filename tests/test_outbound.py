import asyncio
import json
import ssl
import subprocess
from pathlib import Path

from websockets.asyncio.server import serve
from websockets.datastructures import Headers
from websockets.http11 import Response

from mcagent.config import load_config
from mcagent.link.outbound import OutboundLink
from mcagent.link.server import LinkRemoteError, LinkTimeout
from mcagent.protocol import (
    make_error,
    make_event,
    make_request,
    make_result,
    parse_envelope,
)
from tests.conftest import TOKEN, make_raw


def client_cfg(port, **link_overrides):
    raw = make_raw()
    raw["link"].update(
        {
            "mode": "client",
            "host": "127.0.0.1",
            "port": port,
            "token": TOKEN,
            "connect_timeout_seconds": 2,
            "reconnect_max_seconds": 1,
            "request_timeout_seconds": 1,
        }
    )
    raw["link"].update(link_overrides)
    return load_config(raw, env={})


class FakeModServer:
    """Minimal mod-side WS server for exercising the plugin's outbound client."""

    def __init__(self, token=TOKEN, node_id="k1-minekuai", ssl_context=None):
        self.token = token
        self.node_id = node_id
        self.ssl_context = ssl_context
        self.server = None
        self.port = 0
        self.ws = None
        self.welcome = None
        self.connections = 0
        self.requests = []

    def _process(self, connection, request):
        path = str(getattr(request, "path", "")).split("?", 1)[0]
        if path != "/mcagent":
            return Response(404, "Not Found", Headers(), b"not found")
        header = request.headers.get("Authorization", "") or ""
        if header != f"Bearer {self.token}":
            return Response(401, "Unauthorized", Headers(), b"unauthorized")
        return None

    async def _handler(self, ws):
        self.connections += 1
        self.ws = ws
        await ws.send(
            json.dumps(
                make_request(
                    "hello",
                    {
                        "protocol": "1.0",
                        "node_id": self.node_id,
                        "server_name": "k1.minekuai.com:20466",
                        "mc_version": "26.3",
                        "mod_version": "0.1.0",
                        "capabilities": [
                            "status.get@1",
                            "players.list@2",
                            "event.chat@1",
                            "bogus.method@1",
                        ],
                    },
                    "hello-1",
                ),
                ensure_ascii=False,
            )
        )
        try:
            async for raw in ws:
                env = parse_envelope(raw)
                if env.is_response:
                    if str(env.raw.get("id")) == "hello-1":
                        self.welcome = env.raw.get("result")
                    continue
                if env.is_request:
                    method = str(env.raw.get("method", ""))
                    req_id = env.raw.get("id")
                    params = env.raw.get("params") or {}
                    self.requests.append((method, params))
                    if method == "status.get":
                        await ws.send(json.dumps(make_result(req_id, {"ok": True, "echo": params})))
                    elif method == "boom":
                        await ws.send(json.dumps(make_error(req_id, -32005, "denied by guard", {"tier": "T3"})))
                    elif method == "slow":
                        pass
                    else:
                        await ws.send(json.dumps(make_error(req_id, -32003, "unknown method")))
        except Exception:  # noqa: BLE001
            pass

    async def start(self):
        self.server = await serve(
            self._handler, "127.0.0.1", 0, process_request=self._process, ssl=self.ssl_context
        )
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self):
        if self.ws is not None:
            try:
                await self.ws.close()
            except Exception:  # noqa: BLE001
                pass
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()

    async def send_event(self, name, event_id, data):
        await self.ws.send(json.dumps(make_event(name, event_id, data), ensure_ascii=False))


async def wait_until(predicate, timeout=3.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return predicate()


async def test_outbound_connects_hello_requests_events():
    fake = FakeModServer()
    await fake.start()
    events = []

    async def on_event(event, data):
        events.append((event, data))

    link = OutboundLink(client_cfg(fake.port), on_event=on_event)
    await link.start()
    try:
        assert await wait_until(lambda: link.is_connected())
        assert await wait_until(lambda: fake.welcome is not None)
        assert set(fake.welcome["capabilities"]) == {"status.get@1", "players.list@1", "event.chat@1"}
        assert fake.welcome["protocol"] == "1.0"
        assert fake.welcome["policy"]["write_retry"] is False
        info = link.status()
        assert info["connected"] is True and info["mode"] == "client"
        assert info["node_id"] == "k1-minekuai"
        assert info["endpoint"] == f"ws://127.0.0.1:{fake.port}/mcagent"

        out = await link.request("status.get", {"x": 1})
        assert out == {"ok": True, "echo": {"x": 1}}
        assert fake.requests[-1] == ("status.get", {"x": 1})

        try:
            await link.request("boom")
        except LinkRemoteError as exc:
            assert exc.code == -32005 and exc.data == {"tier": "T3"}
        else:
            raise AssertionError("expected LinkRemoteError")

        try:
            await link.request("slow", timeout=0.2)
        except LinkTimeout:
            pass
        else:
            raise AssertionError("expected LinkTimeout")

        await fake.send_event("chat", 1, {"player_name": "Steve", "message": "hi", "is_bot": False})
        await fake.send_event("chat", 1, {"player_name": "Steve", "message": "dup", "is_bot": False})
        await fake.send_event("chat", 3, {"player_name": "Steve", "message": "gap", "is_bot": False})
        assert await wait_until(lambda: len(events) == 2)
        assert events[0] == ("chat", {"player_name": "Steve", "message": "hi", "is_bot": False})
        assert events[1][1]["message"] == "gap"
        assert link.session.event_gaps == 1
    finally:
        await link.stop()
        await fake.stop()


async def test_outbound_wrong_token_is_rejected():
    fake = FakeModServer(token="another-token-" + "x" * 20)
    await fake.start()
    link = OutboundLink(client_cfg(fake.port))
    await link.start()
    try:
        await asyncio.sleep(0.4)
        assert not link.is_connected()
        assert fake.connections == 0
    finally:
        await link.stop()
        await fake.stop()


async def test_outbound_reconnects_after_disconnect():
    fake = FakeModServer()
    await fake.start()
    link = OutboundLink(client_cfg(fake.port))
    await link.start()
    try:
        assert await wait_until(lambda: link.is_connected())
        await fake.ws.close()
        assert await wait_until(lambda: not link.is_connected(), timeout=2.0)
        assert await wait_until(lambda: link.is_connected() and fake.connections >= 2, timeout=6.0)
    finally:
        await link.stop()
        await fake.stop()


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


async def test_outbound_wss_with_ca_cert(tmp_path):
    cert, key = _make_cert(tmp_path)
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(str(cert), str(key))
    fake = FakeModServer(ssl_context=server_ctx)
    await fake.start()
    cfg = client_cfg(
        fake.port,
        tls={"enabled": True, "ca_cert_path": str(cert)},
    )
    link = OutboundLink(cfg)
    await link.start()
    try:
        assert await wait_until(lambda: link.is_connected())
        assert link.status()["endpoint"].startswith("wss://127.0.0.1:")
        out = await link.request("status.get", {})
        assert out["ok"] is True
    finally:
        await link.stop()
        await fake.stop()
