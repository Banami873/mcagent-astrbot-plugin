import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from mcagent.config import ConfigError, load_config
from mcagent.player_client import (
    MccBridgeClient,
    PlayerClientError,
    PlayerClientTimeout,
    PlayerClientUnavailable,
    distance,
    normalize_base_url,
    self_position,
)
from tests.conftest import make_raw


class _Server:
    def __init__(self, handler):
        self.calls = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # silence test output
                return

            def _dispatch(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                payload = json.loads(raw.decode("utf-8")) if raw else None
                outer.calls.append((self.command, self.path, payload))
                status, body = handler(self.command, self.path, payload)
                if isinstance(body, (dict, list)):
                    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                    ctype = "application/json"
                else:
                    data = str(body).encode("utf-8")
                    ctype = "text/plain"
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except OSError:
                    pass

            do_GET = _dispatch
            do_POST = _dispatch

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def test_normalize_base_url_only_loopback_http():
    assert normalize_base_url("http://127.0.0.1:8765") == "http://127.0.0.1:8765"
    assert normalize_base_url(" http://localhost:8765/ ") == "http://localhost:8765"
    assert normalize_base_url("http://[::1]:8765") == "http://[::1]:8765"
    for bad in (
        "",
        "https://127.0.0.1:8765",
        "http://127.0.0.1",
        "http://10.0.0.5:8765",
        "http://example.com:8765",
        "http://user:pass@127.0.0.1:8765",
        "http://127.0.0.1:8765/api",
        "http://127.0.0.1:8765/?x=1",
    ):
        with pytest.raises(ValueError):
            normalize_base_url(bad)


def test_client_uses_only_whitelisted_routes_and_payloads():
    srv = _Server(
        lambda method, path, payload: (
            200,
            {"ok": True, "connected": True} if path in ("/status", "/inventory", "/chat", "/nav") else {"ok": True},
        )
    )
    try:
        client = MccBridgeClient(f"http://127.0.0.1:{srv.port}", timeout_seconds=2)
        assert asyncio.run(client.status())["connected"] is True
        assert asyncio.run(client.inventory())["ok"] is True
        assert asyncio.run(client.chat("你好"))["ok"] is True
        assert asyncio.run(client.nav(1.5, 84, -3, range_radius=2))["ok"] is True
        assert asyncio.run(client.respawn())["ok"] is True
        assert srv.calls == [
            ("GET", "/status", None),
            ("GET", "/inventory", None),
            ("POST", "/chat", {"message": "你好"}),
            ("POST", "/nav", {"x": 1.5, "y": 84.0, "z": -3.0, "range": 2}),
            ("POST", "/respawn", {}),
        ]
        # 角色不得拿到通用命令/宿主通道（只暴露白名单方法）
        public = {name for name in dir(MccBridgeClient) if not name.startswith("_")}
        assert public == {"health", "status", "inventory", "chat", "nav", "respawn"}
    finally:
        srv.close()


def test_remote_error_and_non_json_raise_client_error():
    srv = _Server(
        lambda method, path, payload: (
            (404, {"ok": False, "error": "unknown path"})
            if path == "/nav"
            else (200, "not json")
        )
    )
    try:
        client = MccBridgeClient(f"http://127.0.0.1:{srv.port}", timeout_seconds=2)
        with pytest.raises(PlayerClientError, match="unknown path"):
            asyncio.run(client.nav(0, 64, 0))
        with pytest.raises(PlayerClientError, match="非 JSON"):
            asyncio.run(client.status())
    finally:
        srv.close()


def test_unreachable_and_timeout_are_distinct():
    def slow(method, path, payload):
        time.sleep(0.4)
        return 200, {"ok": True}

    srv = _Server(slow)
    port = srv.port
    client = MccBridgeClient(f"http://127.0.0.1:{port}", timeout_seconds=0.1)
    try:
        with pytest.raises(PlayerClientTimeout):
            asyncio.run(client.status())
    finally:
        srv.close()
    # 未监听的端口 → 不可达
    import socket

    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    dead_port = probe.getsockname()[1]
    probe.close()
    dead = MccBridgeClient(f"http://127.0.0.1:{dead_port}", timeout_seconds=0.5)
    with pytest.raises(PlayerClientUnavailable):
        asyncio.run(dead.status())


def test_status_position_helpers():
    raw = {"connected": True, "self": {"position": {"x": 1, "y": 2.5, "z": -3}}}
    pos = self_position(raw)
    assert pos == (1.0, 2.5, -3.0)
    assert distance(pos, (1.0, 2.5, 1.0)) == 4.0
    assert self_position({"connected": False, "self": None}) is None
    assert self_position({"self": {"position": {"x": "bad"}}}) is None


def test_config_player_client_loopback_only():
    raw = make_raw(player_client={"base_url": "http://127.0.0.1:8765"})
    cfg = load_config(raw, env={})
    assert cfg.player_client.base_url == "http://127.0.0.1:8765"
    assert cfg.features.embodiment is False

    raw = make_raw(player_client={"base_url": "http://192.168.1.5:8765"})
    with pytest.raises(ConfigError, match="回环"):
        load_config(raw, env={})

    raw = make_raw(features={"embodiment": True})
    with pytest.raises(ConfigError, match="player_client.base_url"):
        load_config(raw, env={})

    raw = make_raw(features={"embodiment": True}, player_client={"base_url": "http://127.0.0.1:8765"})
    cfg = load_config(raw, env={})
    assert cfg.features.embodiment is True
    assert cfg.player_client.follow_distance == 3.0

    raw = make_raw(player_client={"base_url": "http://127.0.0.1:8765", "follow_distance": 99})
    with pytest.raises(ConfigError, match="follow_distance"):
        load_config(raw, env={})
