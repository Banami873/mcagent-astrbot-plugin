"""Protocol v1 constants, envelopes, error codes and capability negotiation.

Transport: WebSocket text frames, JSON-RPC 2.0 style envelope.
Server (plugin) -> client (mod): requests only.
Client (mod) -> server (plugin): responses + event notifications.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass
from typing import Any

PROTOCOL_VERSION = "1.0"
PROTOCOL_MAJOR = "1"

# JSON-RPC standard + application codes (see protocol/PROTOCOL.md)
ERR_PARSE = -32700
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_INTERNAL = -32603

ERR_VERSION_MISMATCH = -32001
ERR_UNAUTHORIZED = -32002
ERR_UNKNOWN_METHOD = -32003
ERR_BAD_PARAMS = -32004
ERR_DENIED_BY_GUARD = -32005
ERR_BUSY = -32006
ERR_TIMEOUT = -32007
ERR_INTERNAL_APP = -32008
ERR_RESULT_UNKNOWN = -32009
ERR_UNSUPPORTED = -32010

ERROR_NAMES = {
    ERR_PARSE: "parse_error",
    ERR_INVALID_REQUEST: "invalid_request",
    ERR_METHOD_NOT_FOUND: "method_not_found",
    ERR_INVALID_PARAMS: "invalid_params",
    ERR_INTERNAL: "internal_error",
    ERR_VERSION_MISMATCH: "version_mismatch",
    ERR_UNAUTHORIZED: "unauthorized",
    ERR_UNKNOWN_METHOD: "unknown_method",
    ERR_BAD_PARAMS: "bad_params",
    ERR_DENIED_BY_GUARD: "denied_by_guard",
    ERR_BUSY: "busy",
    ERR_TIMEOUT: "timeout",
    ERR_INTERNAL_APP: "internal_error",
    ERR_RESULT_UNKNOWN: "result_unknown",
    ERR_UNSUPPORTED: "unsupported_capability",
}

SUPPORTED_CAPABILITIES = [
    "status.get@1",
    "players.list@1",
    "player.get@1",
    "command.exec@1",
    "chat.send@1",
    "event.chat@1",
    "event.player@1",
    "event.advancement@1",
    "identity.bind@1",
    "admin.request@1",
    "approval.mc@1",
    "player.message@1",
]


class ProtocolError(Exception):
    def __init__(self, code: int, message: str, data: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data or {}


@dataclass
class Envelope:
    raw: dict[str, Any]

    @property
    def is_response(self) -> bool:
        return "id" in self.raw and ("result" in self.raw or "error" in self.raw)

    @property
    def is_request(self) -> bool:
        return "id" in self.raw and "method" in self.raw

    @property
    def is_event(self) -> bool:
        return "id" not in self.raw and self.raw.get("method") == "event"


def new_id() -> str:
    return uuid.uuid4().hex


def make_request(method: str, params: dict[str, Any] | None = None, request_id: str | None = None) -> dict:
    return {"jsonrpc": "2.0", "id": request_id or new_id(), "method": method, "params": params or {}}


def make_result(request_id: str, result: Any) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def make_error(request_id: str | None, code: int, message: str, data: dict | None = None) -> dict:
    err: dict[str, Any] = {"code": code, "message": message}
    if data:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": err}


def make_event(event: str, event_id: int, data: dict, ts: int | None = None) -> dict:
    return {
        "jsonrpc": "2.0",
        "method": "event",
        "params": {
            "event": event,
            "event_id": event_id,
            "ts": int(time.time() * 1000) if ts is None else ts,
            "data": data,
        },
    }


def parse_envelope(raw: str | bytes) -> Envelope:
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ProtocolError(ERR_PARSE, "frame is not valid UTF-8") from exc
    try:
        msg = json.loads(raw)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ProtocolError(ERR_PARSE, "frame is not valid JSON") from exc
    if not isinstance(msg, dict):
        raise ProtocolError(ERR_INVALID_REQUEST, "envelope must be an object")
    if msg.get("jsonrpc") != "2.0":
        raise ProtocolError(ERR_INVALID_REQUEST, "jsonrpc must be '2.0'")
    return Envelope(msg)


def parse_capability(cap: str) -> tuple[str, int] | None:
    if not isinstance(cap, str) or "@" not in cap:
        return None
    name, _, version = cap.rpartition("@")
    if not name or not version.isdigit():
        return None
    return name, int(version)


def negotiate_capabilities(offered: list[str], supported: list[str] | None = None) -> list[str]:
    """Return capabilities both sides support, keeping the lower version."""

    supported_map = dict(filter(None, (parse_capability(c) for c in (supported or SUPPORTED_CAPABILITIES))))
    result: list[str] = []
    for cap in offered or []:
        parsed = parse_capability(cap)
        if not parsed:
            continue
        name, version = parsed
        if name in supported_map:
            result.append(f"{name}@{min(version, supported_map[name])}")
    # de-duplicate while preserving order
    return list(dict.fromkeys(result))


def has_capability(capabilities: list[str], name: str) -> bool:
    return any((parse_capability(c) or ("", 0))[0] == name for c in capabilities)
