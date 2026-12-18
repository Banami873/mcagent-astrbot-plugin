"""WebSocket server (plugin side) with Bearer auth, TLS and fail-closed guards."""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import logging
import ssl
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from websockets.asyncio.server import ServerConnection, serve
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Response

from ..config import Config
from ..protocol import (
    ERR_BAD_PARAMS,
    ERR_BUSY,
    ERR_INVALID_REQUEST,
    ERR_VERSION_MISMATCH,
    PROTOCOL_MAJOR,
    PROTOCOL_VERSION,
    SUPPORTED_CAPABILITIES,
    ProtocolError,
    make_error,
    make_request,
    make_result,
    negotiate_capabilities,
    parse_envelope,
)

logger = logging.getLogger("mcagent.link")


class LinkNotConnected(RuntimeError):
    pass


class LinkTimeout(TimeoutError):
    pass


class LinkRemoteError(RuntimeError):
    def __init__(self, code: int, message: str, data: dict | None = None):
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.data = data or {}


@dataclass
class NodeSession:
    ws: ServerConnection
    node_id: str
    server_name: str
    mc_version: str
    mod_version: str
    capabilities: list[str]
    connected_at: float
    remote_ip: str
    next_event_id: int = 0
    last_event_id: int = 0
    event_gaps: int = 0
    pending: dict[str, asyncio.Future] = field(default_factory=dict)
    closed: bool = False

    def info(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "server_name": self.server_name,
            "mc_version": self.mc_version,
            "mod_version": self.mod_version,
            "capabilities": self.capabilities,
            "remote_ip": self.remote_ip,
            "connected_at": self.connected_at,
        }


class LinkServer:
    def __init__(
        self,
        config: Config,
        on_event: Callable[[str, dict], Awaitable[None]] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.config = config
        self.on_event = on_event
        self.clock = clock
        self.session: NodeSession | None = None
        self.port: int = config.link.port
        self._server: Any = None
        self._active = 0
        self._failures: dict[str, tuple[int, float]] = {}
        self._send_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()
        self._ssl: ssl.SSLContext | None = None
        self._closed = False

    # ------------------------------------------------------------------ helpers
    def _ssl_context(self) -> ssl.SSLContext | None:
        if not self.config.tls.enabled:
            return None
        if self._ssl is None:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(self.config.tls.cert_file, self.config.tls.key_file)
            self._ssl = ctx
        return self._ssl

    def _ip_allowed(self, ip: str) -> bool:
        allowed = self.config.security.allowed_ips
        if not allowed:
            return True
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return False
        for item in allowed:
            try:
                if "/" in item:
                    if addr in ipaddress.ip_network(item, strict=False):
                        return True
                elif addr == ipaddress.ip_address(item):
                    return True
            except ValueError:
                continue
        return False

    def _authorized(self, request: Any) -> bool:
        header = request.headers.get("Authorization", "") or ""
        prefix = "Bearer "
        if not header.startswith(prefix):
            return False
        supplied = header[len(prefix) :].strip()
        expected = self.config.link.token
        if not expected or not supplied:
            return False
        return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))

    def _process_request(self, connection: ServerConnection, request: Any) -> Response | None:
        cfg = self.config
        path = str(getattr(request, "path", "")).split("?", 1)[0]
        if path != cfg.link.path:
            return Response(404, "Not Found", Headers(), b"not found")
        ip = connection.remote_address[0] if connection.remote_address else ""
        now = self.clock()
        count, blocked_until = self._failures.get(ip, (0, 0.0))
        if blocked_until > now:
            retry = str(int(blocked_until - now) + 1)
            return Response(429, "Too Many Requests", Headers({"Retry-After": retry}), b"too many attempts")
        if not self._ip_allowed(ip):
            logger.warning("link rejected ip not allowed: %s", ip)
            return Response(403, "Forbidden", Headers(), b"forbidden")
        if self._active >= cfg.security.max_connections:
            return Response(503, "Service Unavailable", Headers(), b"too many connections")
        if not self._authorized(request):
            count += 1
            if count >= cfg.security.auth_fail_limit:
                blocked_until = now + cfg.security.auth_fail_cooldown_seconds
                count = 0
                logger.warning("link auth cooldown ip=%s seconds=%s", ip, cfg.security.auth_fail_cooldown_seconds)
            else:
                logger.warning("link auth failed ip=%s count=%s", ip, count)
            self._failures[ip] = (count, blocked_until)
            return Response(401, "Unauthorized", Headers({"WWW-Authenticate": "Bearer"}), b"unauthorized")
        self._failures.pop(ip, None)
        self._active += 1
        return None

    async def _safe_close(self, ws: ServerConnection, code: int = 1000, reason: str = "") -> None:
        try:
            await ws.close(code=code, reason=reason)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        self._closed = False
        self._server = await serve(
            self._handle,
            self.config.link.host,
            self.config.link.port,
            process_request=self._process_request,
            max_size=self.config.link.max_frame_bytes,
            ping_interval=self.config.link.heartbeat_seconds,
            ping_timeout=self.config.link.heartbeat_seconds * 3,
            ssl=self._ssl_context(),
        )
        try:
            self.port = self._server.sockets[0].getsockname()[1]
        except Exception:  # noqa: BLE001
            self.port = self.config.link.port

    async def stop(self) -> None:
        self._closed = True
        session = self.session
        self.session = None
        if session is not None:
            session.closed = True
            self._fail_pending(session, LinkNotConnected("link server stopped"))
            await self._safe_close(session.ws, 1001, "server stopping")
        if self._server is not None:
            self._server.close()
            try:
                await self._server.wait_closed()
            except Exception:  # noqa: BLE001
                pass
            self._server = None
        for task in list(self._tasks):
            task.cancel()
        self._tasks.clear()

    # ------------------------------------------------------------------ connection handling
    def _fail_pending(self, session: NodeSession, exc: Exception) -> None:
        for fut in list(session.pending.values()):
            if not fut.done():
                fut.set_exception(exc)
        session.pending.clear()

    async def _handle(self, ws: ServerConnection) -> None:
        ip = ws.remote_address[0] if ws.remote_address else ""
        session: NodeSession | None = None
        try:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
            except (asyncio.TimeoutError, ConnectionClosed):
                await self._safe_close(ws, 1008, "hello timeout")
                return

            try:
                env = parse_envelope(raw)
                if not env.is_request or env.raw.get("method") != "hello":
                    raise ProtocolError(ERR_INVALID_REQUEST, "first message must be hello")
                req_id = str(env.raw.get("id"))
                params = env.raw.get("params") or {}
                if not isinstance(params, dict):
                    raise ProtocolError(ERR_BAD_PARAMS, "params must be an object")
                protocol = str(params.get("protocol", ""))
                if protocol.split(".")[0] != PROTOCOL_MAJOR:
                    await self._send(ws, make_error(req_id, ERR_VERSION_MISMATCH, f"protocol major mismatch: {protocol}"))
                    await self._safe_close(ws, 1002, "version mismatch")
                    return
                node_id = str(params.get("node_id", "")).strip()
                if not node_id or len(node_id) > 64:
                    raise ProtocolError(ERR_BAD_PARAMS, "node_id required (1-64 chars)")
                offered = params.get("capabilities") or []
                if not isinstance(offered, list):
                    raise ProtocolError(ERR_BAD_PARAMS, "capabilities must be a list")
            except ProtocolError as exc:
                await self._send(ws, make_error(None, exc.code, exc.message, exc.data))
                await self._safe_close(ws, 1002, "bad hello")
                return

            existing = self.session
            if existing is not None and not existing.closed:
                if existing.node_id != node_id:
                    await self._send(
                        ws, make_error(req_id, ERR_BUSY, f"another node is connected: {existing.node_id}")
                    )
                    await self._safe_close(ws, 1013, "busy")
                    return
                existing.closed = True
                self._fail_pending(existing, LinkNotConnected("replaced by a new connection"))
                await self._safe_close(existing.ws, 4001, "replaced by a new connection")

            negotiated = negotiate_capabilities(offered, SUPPORTED_CAPABILITIES)
            session = NodeSession(
                ws=ws,
                node_id=node_id,
                server_name=str(params.get("server_name", ""))[:64],
                mc_version=str(params.get("mc_version", ""))[:32],
                mod_version=str(params.get("mod_version", ""))[:32],
                capabilities=negotiated,
                connected_at=self.clock(),
                remote_ip=ip,
            )
            self.session = session
            welcome = make_result(
                req_id,
                {
                    "server_id": node_id,
                    "protocol": PROTOCOL_VERSION,
                    "capabilities": negotiated,
                    "policy": {
                        "max_frame_bytes": self.config.link.max_frame_bytes,
                        "request_timeout_seconds": self.config.link.request_timeout_seconds,
                        "write_retry": False,
                    },
                },
            )
            await self._send(ws, welcome)
            logger.info("link node connected: %s (%s) capabilities=%s", node_id, ip, negotiated)

            async for raw in ws:
                await self._on_frame(session, raw)
        except ConnectionClosed:
            pass
        except Exception:  # noqa: BLE001
            logger.exception("link handler error")
        finally:
            self._active = max(0, self._active - 1)
            if session is not None:
                session.closed = True
                self._fail_pending(session, LinkNotConnected("connection closed"))
                if self.session is session:
                    self.session = None
                    logger.info("link node disconnected: %s", session.node_id)

    async def _on_frame(self, session: NodeSession, raw: str | bytes) -> None:
        try:
            env = parse_envelope(raw)
        except ProtocolError as exc:
            await self._send(session.ws, make_error(None, exc.code, exc.message))
            return

        if env.is_response:
            req_id = str(env.raw.get("id"))
            fut = session.pending.pop(req_id, None)
            if fut is None or fut.done():
                return
            if "error" in env.raw:
                err = env.raw.get("error") or {}
                fut.set_exception(
                    LinkRemoteError(int(err.get("code", -32008)), str(err.get("message", "error")), err.get("data"))
                )
            else:
                fut.set_result(env.raw.get("result"))
            return

        if env.is_event:
            params = env.raw.get("params") or {}
            if not isinstance(params, dict):
                return
            event = str(params.get("event", ""))
            try:
                event_id = int(params.get("event_id", 0))
            except (TypeError, ValueError):
                event_id = 0
            if event_id and event_id <= session.last_event_id:
                return  # duplicate
            if event_id and session.last_event_id and event_id > session.last_event_id + 1:
                session.event_gaps += 1
                logger.warning(
                    "link event gap on %s: last=%s got=%s", session.node_id, session.last_event_id, event_id
                )
            if event_id:
                session.last_event_id = event_id
            data = params.get("data") if isinstance(params.get("data"), dict) else {}
            if self.on_event is not None:
                task = asyncio.create_task(self._dispatch(event, data))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            return

    async def _dispatch(self, event: str, data: dict) -> None:
        try:
            await self.on_event(event, data)  # type: ignore[misc]
        except Exception:  # noqa: BLE001
            logger.exception("event handler failed: %s", event)

    async def _send(self, ws: ServerConnection, payload: dict) -> None:
        async with self._send_lock:
            await ws.send(json.dumps(payload, ensure_ascii=False))

    # ------------------------------------------------------------------ public API
    def is_connected(self) -> bool:
        return self.session is not None and not self.session.closed

    def status(self) -> dict[str, Any]:
        session = self.session
        if session is None or session.closed:
            return {"connected": False, "listening": f"{self.config.link.host}:{self.port}"}
        return {"connected": True, "listening": f"{self.config.link.host}:{self.port}", **session.info()}

    async def request(self, method: str, params: dict | None = None, timeout: float | None = None) -> Any:
        session = self.session
        if session is None or session.closed:
            raise LinkNotConnected("mod node is not connected")
        request_id = uuid.uuid4().hex
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        session.pending[request_id] = fut
        payload = make_request(method, params or {}, request_id)
        try:
            await self._send(session.ws, payload)
        except Exception as exc:  # noqa: BLE001
            session.pending.pop(request_id, None)
            raise LinkNotConnected(f"send failed: {exc}") from exc
        wait = self.config.link.request_timeout_seconds if timeout is None else timeout
        try:
            return await asyncio.wait_for(fut, timeout=wait)
        except asyncio.TimeoutError as exc:
            session.pending.pop(request_id, None)
            raise LinkTimeout(f"{method} timed out after {wait}s; result unknown") from exc
