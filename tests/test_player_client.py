import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from mcagent.config import ConfigError, load_config
from mcagent.player_client import (
    MccBridgeClient,
    McagentBodyClient,
    PlayerClientError,
    PlayerClientTimeout,
    PlayerClientUnavailable,
    connection_state,
    create_player_client,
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
        assert srv.calls == [
            ("GET", "/status", None),
            ("GET", "/inventory", None),
            ("POST", "/chat", {"message": "你好"}),
            ("POST", "/nav", {"x": 1.5, "y": 84.0, "z": -3.0, "range": 2}),
        ]
        # 角色不得拿到通用命令/宿主通道（只暴露白名单方法）
        public = {name for name in dir(MccBridgeClient) if not name.startswith("_")}
        assert public == {"health", "status", "inventory", "chat", "nav"}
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


def test_config_backend_defaults_to_body_and_rejects_unknown():
    cfg = load_config(make_raw(player_client={"base_url": "http://127.0.0.1:8765"}), env={})
    assert cfg.player_client.backend == "mcagent-body"
    cfg = load_config(
        make_raw(player_client={"backend": "mcc", "base_url": "http://127.0.0.1:8765"}), env={}
    )
    assert cfg.player_client.backend == "mcc"
    with pytest.raises(ConfigError, match="player_client.backend"):
        load_config(make_raw(player_client={"backend": "console"}), env={})


def test_create_player_client_selects_backend():
    body_cfg = load_config(make_raw(player_client={"base_url": "http://127.0.0.1:8765"}), env={})
    assert isinstance(create_player_client(body_cfg.player_client), McagentBodyClient)
    mcc_cfg = load_config(
        make_raw(player_client={"backend": "mcc", "base_url": "http://127.0.0.1:8765"}), env={}
    )
    assert isinstance(create_player_client(mcc_cfg.player_client), MccBridgeClient)


def test_body_client_uses_only_whitelist_routes_and_payloads():
    srv = _Server(lambda method, path, payload: (200, {"ok": True, "accepted": True}))
    try:
        client = McagentBodyClient(f"http://127.0.0.1:{srv.port}", timeout_seconds=2)
        assert asyncio.run(client.health())["ok"] is True
        assert asyncio.run(client.status())["ok"] is True
        assert asyncio.run(client.chat("你好", request_id="c1"))["accepted"] is True
        assert asyncio.run(
            client.move(1.5, 64, -3, range_radius=2, timeout_ms=1500, request_id="m1")
        )["ok"] is True
        assert asyncio.run(client.stop(request_id="s1"))["ok"] is True
        assert asyncio.run(client.quit())["ok"] is True
        assert asyncio.run(client.login())["ok"] is True
        assert asyncio.run(client.task_catalog())["ok"] is True
        assert asyncio.run(
            client.task_run(
                run_id="r1",
                task="woodcut.gather",
                params={"count": 2},
                scope={"regions": [{"id": "home_yard", "min": {"x": -4, "y": 63, "z": -4}, "max": {"x": 4, "y": 67, "z": 4}}]},
            )
        )["ok"] is True
        assert asyncio.run(client.task_status())["ok"] is True
        assert asyncio.run(client.task_cancel("r1", "玩家叫停"))["ok"] is True
        assert asyncio.run(client.storage_ledger())["ok"] is True
        assert asyncio.run(client.l2_actions())["ok"] is True
        assert asyncio.run(
            client.l2_run(
                "dig_block",
                {"x": 0, "y": 64, "z": 0},
                scope={"regions": [{"id": "yard", "min": {"x": -2, "y": 63, "z": -2}, "max": {"x": 2, "y": 67, "z": 2}}]},
                timeout_ms=5000,
            )
        )["ok"] is True
        assert srv.calls == [
            ("GET", "/health", None),
            ("GET", "/status", None),
            ("POST", "/chat", {"text": "你好", "request_id": "c1"}),
            ("POST", "/move", {"x": 1.5, "y": 64.0, "z": -3.0, "range": 2, "timeout_ms": 1500, "request_id": "m1"}),
            ("POST", "/stop", {"request_id": "s1"}),
            ("POST", "/quit", {}),
            ("POST", "/login", {}),
            ("GET", "/tasks/catalog", None),
            ("POST", "/tasks/run", {
                "run_id": "r1",
                "task": "woodcut.gather",
                "params": {"count": 2},
                "scope": {"regions": [{"id": "home_yard", "min": {"x": -4, "y": 63, "z": -4}, "max": {"x": 4, "y": 67, "z": 4}}]},
            }),
            ("GET", "/tasks/status", None),
            ("POST", "/tasks/cancel", {"run_id": "r1", "reason": "玩家叫停"}),
            ("GET", "/storage/ledger", None),
            ("GET", "/l2/actions", None),
            ("POST", "/l2/run", {
                "action": "dig_block",
                "params": {"x": 0, "y": 64, "z": 0},
                "scope": {"regions": [{"id": "yard", "min": {"x": -2, "y": 63, "z": -2}, "max": {"x": 2, "y": 67, "z": 2}}]},
                "timeout_ms": 5000,
            }),
        ]
        # 白名单只含已实现路由（Phase 2 + L1 首批 inventory/equip/toss/eat/interact + follow/flee
        # + 主动下线 quit / 叫醒上线 login + T3 任务目录/提交/查询/取消 + ADR 0002 L2 动作目录/执行）；
        # 不冒称 /nav、/command、/host、截图等尚未实现的能力可用
        public = {name for name in dir(McagentBodyClient) if not name.startswith("_")}
        assert public == {"health", "status", "chat", "move", "stop", "turn", "swim", "shield", "walk_through_door", "inventory", "sort_inventory", "equip", "toss", "eat", "interact", "follow", "flee", "quit", "login", "task_catalog", "task_run", "task_status", "task_cancel", "storage_ledger", "l2_actions", "l2_run"}
    finally:
        srv.close()


def test_body_l2_run_returns_failure_receipt_and_keeps_http_errors():
    def handler(method, path, payload):
        if path == "/l2/run" and payload and payload.get("action") == "bad":
            return 400, {"error": "unknown_action"}
        return 200, {
            "ok": False,
            "action": "dig_block",
            "status": "failed",
            "summary": "dig_block 失败: out_of_scope",
            "reason": "out_of_scope",
            "at": 1,
            "data": {"detail": "破坏 需要授权区域"},
        }

    srv = _Server(handler)
    try:
        client = McagentBodyClient(f"http://127.0.0.1:{srv.port}", timeout_seconds=2)
        receipt = asyncio.run(client.l2_run("dig_block", {"x": 1, "y": 64, "z": 1}))
        assert receipt["ok"] is False and receipt["reason"] == "out_of_scope"
        # 未给 scope/timeout_ms 时不出现在 payload 中（最小请求体）
        assert srv.calls[-1] == ("POST", "/l2/run", {"action": "dig_block", "params": {"x": 1, "y": 64, "z": 1}})
        with pytest.raises(PlayerClientError, match="unknown_action"):
            asyncio.run(client.l2_run("bad", {}))
    finally:
        srv.close()


def test_body_client_surfaces_sidecar_error_codes():
    srv = _Server(
        lambda method, path, payload: (409, {"error": "busy" if path == "/move" else "not_connected"})
    )
    try:
        client = McagentBodyClient(f"http://127.0.0.1:{srv.port}", timeout_seconds=2)
        with pytest.raises(PlayerClientError, match="busy"):
            asyncio.run(client.move(1, 64, 1))
        with pytest.raises(PlayerClientError, match="not_connected"):
            asyncio.run(client.chat("hi"))
    finally:
        srv.close()


def test_body_client_explains_admission_busy():
    active = {"run_id": "r-1", "task": "terrain.flatten", "priority": 500}
    srv = _Server(
        lambda method, path, payload: (
            409,
            {
                "error": "busy",
                "reason": "self_defense_paused" if path == "/turn" else "busy",
                "active": active,
            },
        )
    )
    try:
        client = McagentBodyClient(f"http://127.0.0.1:{srv.port}", timeout_seconds=2)
        with pytest.raises(PlayerClientError, match="terrain.flatten") as info:
            asyncio.run(client.move(1, 64, 1))
        assert "run_id=r-1" in str(info.value)
        with pytest.raises(PlayerClientError, match="自保反射"):
            asyncio.run(client.turn(1, 64, 1))
    finally:
        srv.close()


def test_connection_state_distinguishes_manual_exit_and_disconnect():
    assert connection_state({"state": "connected", "connected": True}) == "connected"
    assert connection_state({"state": "disconnected", "connected": False, "manual_exit": False}) == "disconnected"
    assert connection_state({"state": "quit", "manual_exit": True}) == "manual_exit"
    assert connection_state({"state": "connecting"}) == "connecting"
    assert connection_state({"client_status": "Connected"}) == "connected"
    assert connection_state({"client_status": "Disconnected"}) == "disconnected"
    assert connection_state({"connected": True}) == "connected"
    assert connection_state(None) == "unknown"
    assert connection_state({"foo": 1}) == "unknown"


def test_self_position_accepts_body_flat_shape():
    assert self_position({"self": {"x": 1, "y": 2.5, "z": -3}}) == (1.0, 2.5, -3.0)
    assert self_position({"self": {"x": "bad", "y": 1, "z": 1}}) is None


def test_body_l1_client_routes_and_payloads():
    def handler(method, path, payload):
        return 200, {"ok": True, "method": method, "path": path, "payload": payload}

    srv = _Server(handler)
    try:
        client = McagentBodyClient(f"http://127.0.0.1:{srv.port}")
        assert asyncio.run(client.turn(1.0, 64.0, -3.0))["path"] == "/turn"
        assert asyncio.run(client.inventory())["path"] == "/inventory"
        assert asyncio.run(client.sort_inventory())["path"] == "/sort"
        asyncio.run(client.equip("iron_pickaxe", "hand"))
        asyncio.run(client.equip("iron_helmet", "head"))
        asyncio.run(client.toss("cobblestone", 2))
        asyncio.run(client.eat("bread"))
        asyncio.run(client.eat())
        asyncio.run(client.interact(1.2, 64, -3))
        assert asyncio.run(client.swim(3.0, 64.0, 1.0))["path"] == "/swim"
        assert asyncio.run(client.shield(1500))["path"] == "/shield"
        assert asyncio.run(client.walk_through_door(16, 111, 0, 18.0, 111, 0.5))["path"] == "/walk_through_door"
        assert srv.calls[0] == ("POST", "/turn", {"x": 1.0, "y": 64.0, "z": -3.0})
        assert srv.calls[1] == ("GET", "/inventory", None)
        assert srv.calls[2] == ("POST", "/sort", {})
        assert srv.calls[3] == ("POST", "/equip", {"item": "iron_pickaxe", "destination": "hand"})
        assert srv.calls[4] == ("POST", "/equip", {"item": "iron_helmet", "destination": "head"})
        assert srv.calls[5] == ("POST", "/toss", {"item": "cobblestone", "count": 2})
        assert srv.calls[6] == ("POST", "/eat", {"item": "bread"})
        assert srv.calls[7] == ("POST", "/eat", {})
        assert srv.calls[8] == ("POST", "/interact", {"x": 1.2, "y": 64.0, "z": -3.0})
        assert srv.calls[9] == ("POST", "/swim", {"x": 3.0, "y": 64.0, "z": 1.0, "range": 1, "timeout_ms": 20000})
        assert srv.calls[10] == ("POST", "/shield", {"hold_ms": 1500})
        assert srv.calls[11] == ("POST", "/walk_through_door", {"x": 16, "y": 111, "z": 0, "to_x": 18.0, "to_y": 111.0, "to_z": 0.5, "timeout_ms": 4000})
    finally:
        srv.close()


def test_body_l1_client_error_maps_to_player_client_error():
    def handler(method, path, payload):
        return 404, {"error": "item_not_found"}

    srv = _Server(handler)
    try:
        client = McagentBodyClient(f"http://127.0.0.1:{srv.port}")
        with pytest.raises(PlayerClientError) as exc:
            asyncio.run(client.equip("diamond", "hand"))
        assert "item_not_found" in str(exc.value)
    finally:
        srv.close()


def test_l1_write_unwraps_unified_receipt():
    from mcagent.player_client import _unwrap_write

    assert _unwrap_write({"ok": True, "reason": None, "state": {"fled": True}}) == {"fled": True}
    assert _unwrap_write({"fled": True}) == {"fled": True}


def test_max_inflight_requests_caps_concurrent_requests():
    import asyncio
    import time

    from mcagent.player_client import McagentBodyClient

    client = McagentBodyClient("http://127.0.0.1:8765", timeout_seconds=1.0, max_inflight=2)
    state = {"cur": 0, "max": 0}

    def fake_sync(method, path, payload, timeout, *, raise_on_error=True):
        state["cur"] += 1
        state["max"] = max(state["max"], state["cur"])
        time.sleep(0.05)
        state["cur"] -= 1
        return {"ok": True, "state": {}}

    client._request_sync = fake_sync

    async def run():
        await asyncio.gather(*[client.status() for _ in range(6)])

    asyncio.run(run())
    assert state["max"] <= 2
    assert state["max"] >= 1
