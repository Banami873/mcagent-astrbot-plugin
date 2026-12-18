"""Lightweight WS client used by tests and tooling (mimics the mod side)."""

from __future__ import annotations

import asyncio
import json
import ssl
from typing import Any

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from ..protocol import ProtocolError, make_error, make_request, make_result, parse_envelope


class LinkClient:
    def __init__(
        self,
        uri: str,
        token: str,
        *,
        ssl_context: ssl.SSLContext | None = None,
        max_size: int = 262144,
        open_timeout: float = 5.0,
    ):
        self.uri = uri
        self.token = token
        self.ssl_context = ssl_context
        self.max_size = max_size
        self.open_timeout = open_timeout
        self.ws: Any = None
        self._pending: dict[str, asyncio.Future] = {}
        self._events: asyncio.Queue[dict] = asyncio.Queue()
        self._reader: asyncio.Task | None = None
        self._next_id = 0
        # Optional async/sync callable (method, params) -> result, used to answer
        # server->client requests in tests (mimics the mod).
        self.request_handler: Any = None
        self.received_requests: list[tuple[str, dict]] = []

    async def connect(self) -> None:
        self.ws = await connect(
            self.uri,
            additional_headers={"Authorization": f"Bearer {self.token}"},
            ssl=self.ssl_context,
            max_size=self.max_size,
            open_timeout=self.open_timeout,
            ping_interval=None,
        )
        self._reader = asyncio.create_task(self._read_loop())

    async def _read_loop(self) -> None:
        try:
            async for raw in self.ws:
                try:
                    env = parse_envelope(raw)
                except ProtocolError:
                    continue
                if env.is_response:
                    req_id = str(env.raw.get("id"))
                    fut = self._pending.pop(req_id, None)
                    if fut is not None and not fut.done():
                        fut.set_result(env.raw)
                elif env.is_event:
                    params = env.raw.get("params") or {}
                    await self._events.put(params)
                elif env.is_request:
                    asyncio.create_task(self._answer_request(env.raw))
        except ConnectionClosed:
            pass
        finally:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(ConnectionClosed(None, None))
            self._pending.clear()

    async def _answer_request(self, raw: dict) -> None:
        req_id = str(raw.get("id"))
        method = str(raw.get("method", ""))
        params = raw.get("params") or {}
        self.received_requests.append((method, params))
        if self.request_handler is None:
            await self.ws.send(json.dumps(make_error(req_id, -32003, f"no handler for {method}")))
            return
        try:
            result = self.request_handler(method, params)
            if asyncio.iscoroutine(result):
                result = await result
            await self.ws.send(json.dumps(make_result(req_id, result), ensure_ascii=False))
        except Exception as exc:  # noqa: BLE001
            code = getattr(exc, "code", -32008)
            await self.ws.send(json.dumps(make_error(req_id, code, str(exc))))

    def _new_id(self) -> str:
        self._next_id += 1
        return str(self._next_id)

    async def request(self, method: str, params: dict | None = None, timeout: float = 5.0) -> dict:
        """Send a request and return the raw response envelope."""

        if self.ws is None:
            raise RuntimeError("not connected")
        req_id = self._new_id()
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        await self.ws.send(json.dumps(make_request(method, params or {}, req_id), ensure_ascii=False))
        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending.pop(req_id, None)

    async def hello(
        self,
        node_id: str = "test-node",
        *,
        protocol: str = "1.0",
        capabilities: list[str] | None = None,
        server_name: str = "测试服",
        mc_version: str = "26.3",
        mod_version: str = "0.1.0",
    ) -> dict:
        caps = capabilities if capabilities is not None else [
            "status.get@1",
            "players.list@1",
            "player.get@1",
            "command.exec@1",
            "chat.send@1",
            "event.chat@1",
        ]
        return await self.request(
            "hello",
            {
                "protocol": protocol,
                "node_id": node_id,
                "server_name": server_name,
                "mc_version": mc_version,
                "mod_version": mod_version,
                "capabilities": caps,
            },
        )

    async def send_event(self, event: str, event_id: int, data: dict) -> None:
        payload = {
            "jsonrpc": "2.0",
            "method": "event",
            "params": {"event": event, "event_id": event_id, "ts": 0, "data": data},
        }
        await self.ws.send(json.dumps(payload, ensure_ascii=False))

    async def next_event(self, timeout: float = 2.0) -> dict | None:
        try:
            return await asyncio.wait_for(self._events.get(), timeout=timeout)
        except asyncio.TimeoutError:
            return None

    async def close(self) -> None:
        if self.ws is not None:
            try:
                await self.ws.close()
            except Exception:  # noqa: BLE001
                pass
        if self._reader is not None:
            self._reader.cancel()
            try:
                await self._reader
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._reader = None
        self.ws = None
