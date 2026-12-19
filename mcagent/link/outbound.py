"""Outbound WS client (plugin side) used when ``link.mode == "client"``.

This is the Adapter-style direction: the plugin dials the WebSocket server
hosted by the Fabric mod (e.g. on a Minekuai panel server), so the local
AstrBot never needs an inbound port.  Wire protocol semantics stay the same as
in server mode: after the transport opens, the mod sends the ``hello`` request
and the plugin answers with the welcome result; the plugin then sends requests
to the mod, and the mod pushes events.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import ssl
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from ..config import Config
from ..protocol import (
    ERR_BAD_PARAMS,
    ERR_INVALID_REQUEST,
    ERR_UNKNOWN_METHOD,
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
from .server import LinkNotConnected, LinkRemoteError, LinkTimeout

logger = logging.getLogger("mcagent.link")

HELLO_TIMEOUT_SECONDS = 5.0


@dataclass
class OutboundSession:
    node_id: str
    server_name: str
    mc_version: str
    mod_version: str
    capabilities: list[str]
    connected_at: float
    remote_ip: str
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


class OutboundLink:
    """Plugin-as-WS-client link with reconnect, request correlation and events."""

    def __init__(
        self,
        config: Config,
        on_event: Callable[[str, dict], Awaitable[None]] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.config = config
        self.on_event = on_event
        self.clock = clock
        self.session: OutboundSession | None = None
        self.port: int = config.link.port
        self._ws: Any = None
        self._loop_task: asyncio.Task | None = None
        self._tasks: set[asyncio.Task] = set()
        self._send_lock = asyncio.Lock()
        self._hello_fut: asyncio.Future | None = None
        self._running = False
        self._closed = False

    # ------------------------------------------------------------------ helpers
    @property
    def endpoint(self) -> str:
        scheme = "wss" if self.config.tls.enabled else "ws"
        host = self.config.link.host
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"{scheme}://{host}:{self.config.link.port}{self.config.link.path}"

    def _ssl_context(self) -> ssl.SSLContext | None:
        if not self.config.tls.enabled:
            return None
        ca = self.config.tls.ca_cert_path
        if ca:
            return ssl.create_default_context(cafile=ca)
        return ssl.create_default_context()

    def _fail_pending(self, session: OutboundSession, exc: Exception) -> None:
        for fut in list(session.pending.values()):
            if not fut.done():
                fut.set_exception(exc)
        session.pending.clear()

    async def _dispatch(self, event: str, data: dict) -> None:
        try:
            await self.on_event(event, data)  # type: ignore[misc]
        except Exception:  # noqa: BLE001
            logger.exception("event handler failed: %s", event)

    async def _send(self, payload: dict) -> None:
        ws = self._ws
        if ws is None:
            raise LinkNotConnected("not connected")
        async with self._send_lock:
            await ws.send(json.dumps(payload, ensure_ascii=False))

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._closed = False
        self._loop_task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        self._running = False
        self._closed = True
        ws = self._ws
        self._ws = None
        if ws is not None:
            with suppress(Exception):
                await ws.close(code=1001, reason="client stopping")
        loop_task = self._loop_task
        self._loop_task = None
        if loop_task is not None and loop_task is not asyncio.current_task():
            loop_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await loop_task
        session = self.session
        if session is not None:
            session.closed = True
            self._fail_pending(session, LinkNotConnected("link client stopped"))
            self.session = None
        for task in list(self._tasks):
            task.cancel()
        self._tasks.clear()

    async def _run_loop(self) -> None:
        attempt = 0
        while self._running:
            was_connected = False
            try:
                was_connected = await self._connect_and_serve()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("link connect to %s failed: %s", self.endpoint, exc)
            if not self._running:
                break
            attempt = 0 if was_connected else attempt + 1
            base = 2 ** max(0, min(attempt - 1, 6))
            capped = min(base, self.config.link.reconnect_max_seconds)
            delay = max(0.2, capped * (0.5 + random.random() * 0.5))
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise

    async def _connect_and_serve(self) -> bool:
        uri = self.endpoint
        ws = await connect(
            uri,
            additional_headers={"Authorization": f"Bearer {self.config.link.token}"},
            ssl=self._ssl_context(),
            max_size=self.config.link.max_frame_bytes,
            open_timeout=self.config.link.connect_timeout_seconds,
            ping_interval=self.config.link.heartbeat_seconds,
            ping_timeout=self.config.link.heartbeat_seconds * 3,
            close_timeout=2,
            proxy=None,
        )
        self._ws = ws
        loop = asyncio.get_running_loop()
        hello_fut: asyncio.Future = loop.create_future()
        self._hello_fut = hello_fut
        reader = asyncio.create_task(self._read_loop(ws))
        connected = False
        try:
            await asyncio.wait_for(asyncio.shield(hello_fut), timeout=HELLO_TIMEOUT_SECONDS)
            connected = True
            await reader
            return True
        except asyncio.TimeoutError:
            logger.warning("link hello timeout from %s", uri)
            return False
        finally:
            reader.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await reader
            with suppress(Exception):
                await ws.close()
            self._ws = None
            self._hello_fut = None
            session = self.session
            if session is not None:
                session.closed = True
                self._fail_pending(session, LinkNotConnected("connection closed"))
                if self.session is session:
                    self.session = None
            if connected:
                logger.info("link disconnected from %s", uri)

    async def _read_loop(self, ws: Any) -> None:
        try:
            async for raw in ws:
                await self._on_frame(raw)
        except ConnectionClosed:
            pass

    # ------------------------------------------------------------------ frames
    async def _on_frame(self, raw: str | bytes) -> None:
        try:
            env = parse_envelope(raw)
        except ProtocolError as exc:
            logger.warning("link bad frame from mod: %s", exc.message)
            return

        if env.is_response:
            req_id = str(env.raw.get("id"))
            session = self.session
            if session is None:
                return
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
            session = self.session
            if session is None:
                return
            params = env.raw.get("params") or {}
            if not isinstance(params, dict):
                return
            event = str(params.get("event", ""))
            try:
                event_id = int(params.get("event_id", 0))
            except (TypeError, ValueError):
                event_id = 0
            if event_id and event_id <= session.last_event_id:
                return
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

        if env.is_request:
            await self._handle_request(env.raw)

    async def _handle_request(self, raw: dict) -> None:
        req_id = raw.get("id")
        method = str(raw.get("method", ""))
        params = raw.get("params") or {}
        if not isinstance(params, dict):
            params = {}
        if method == "hello":
            await self._handle_hello(str(req_id), params)
            return
        with suppress(Exception):
            await self._send(make_error(req_id, ERR_UNKNOWN_METHOD, f"unknown method: {method}"))

    async def _handle_hello(self, req_id: str, params: dict) -> None:
        hello_fut = self._hello_fut
        try:
            protocol = str(params.get("protocol", ""))
            if protocol.split(".")[0] != PROTOCOL_MAJOR:
                with suppress(Exception):
                    await self._send(
                        make_error(req_id, ERR_VERSION_MISMATCH, f"protocol major mismatch: {protocol}")
                    )
                raise ProtocolError(ERR_VERSION_MISMATCH, f"protocol major mismatch: {protocol}")
            node_id = str(params.get("node_id", "")).strip()
            if not node_id or len(node_id) > 64:
                raise ProtocolError(ERR_BAD_PARAMS, "node_id required (1-64 chars)")
            offered = params.get("capabilities") or []
            if not isinstance(offered, list):
                raise ProtocolError(ERR_BAD_PARAMS, "capabilities must be a list")
        except ProtocolError as exc:
            with suppress(Exception):
                await self._send(make_error(req_id, exc.code, exc.message, exc.data))
            if hello_fut is not None and not hello_fut.done():
                hello_fut.set_exception(exc)
            return

        negotiated = negotiate_capabilities([str(c) for c in offered], SUPPORTED_CAPABILITIES)
        ws = self._ws
        remote_ip = ""
        addr = getattr(ws, "remote_address", None) if ws is not None else None
        if isinstance(addr, tuple) and addr:
            remote_ip = str(addr[0])
        session = OutboundSession(
            node_id=node_id,
            server_name=str(params.get("server_name", ""))[:64],
            mc_version=str(params.get("mc_version", ""))[:32],
            mod_version=str(params.get("mod_version", ""))[:32],
            capabilities=negotiated,
            connected_at=self.clock(),
            remote_ip=remote_ip,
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
        try:
            await self._send(welcome)
        except Exception as exc:  # noqa: BLE001
            session.closed = True
            self.session = None
            if hello_fut is not None and not hello_fut.done():
                hello_fut.set_exception(LinkNotConnected(f"send welcome failed: {exc}"))
            return
        if hello_fut is not None and not hello_fut.done():
            hello_fut.set_result(True)
        logger.info("link connected: %s (%s) capabilities=%s", node_id, remote_ip, negotiated)

    # ------------------------------------------------------------------ public API
    def is_connected(self) -> bool:
        return self.session is not None and not self.session.closed and self._ws is not None

    def status(self) -> dict[str, Any]:
        session = self.session
        endpoint = self.endpoint
        if session is None or session.closed:
            return {"connected": False, "mode": "client", "endpoint": endpoint}
        return {"connected": True, "mode": "client", "endpoint": endpoint, **session.info()}

    async def request(self, method: str, params: dict | None = None, timeout: float | None = None) -> Any:
        session = self.session
        if session is None or session.closed or self._ws is None:
            raise LinkNotConnected("mod node is not connected")
        request_id = uuid.uuid4().hex
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        session.pending[request_id] = fut
        payload = make_request(method, params or {}, request_id)
        try:
            await self._send(payload)
        except Exception as exc:  # noqa: BLE001
            session.pending.pop(request_id, None)
            raise LinkNotConnected(f"send failed: {exc}") from exc
        wait = self.config.link.request_timeout_seconds if timeout is None else timeout
        try:
            return await asyncio.wait_for(fut, timeout=wait)
        except asyncio.TimeoutError as exc:
            session.pending.pop(request_id, None)
            raise LinkTimeout(f"{method} timed out after {wait}s; result unknown") from exc
