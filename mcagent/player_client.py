"""MCC remote bridge HTTP client for mono's in-game character (U06 / L1).

Talks only to a loopback HTTP endpoint owned by the locally running
``mcc-remote-bridge`` plugin (default ``http://127.0.0.1:8765``).  Only the
whitelisted routes used by L1 skills are exposed here: ``/health``,
``/status``, ``/inventory``, ``/chat``, ``/nav`` and ``/respawn`` (the latter
only lets a dead character respawn at its spawn point).  The bridge's generic
``/command`` and ``/host`` routes are deliberately never called: the character
does not get a general host/console/command channel (SPEC L1/G10 requirement).
"""

from __future__ import annotations

import asyncio
import http.client
import json
import socket
from typing import Any
from urllib.parse import urlsplit

# Hosts the game control API is allowed to live on.  The bridge binds
# 127.0.0.1 by default; anything non-loopback would expose the character
# control interface to the network and is rejected fail-closed.
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


class PlayerClientError(RuntimeError):
    """Bridge call failed or returned an unusable response."""


class PlayerClientTimeout(PlayerClientError):
    """Bridge call did not answer in time (write state may be unknown)."""


class PlayerClientUnavailable(PlayerClientError):
    """Bridge is unreachable (connection refused / reset)."""


def normalize_base_url(base_url: str) -> str:
    """Validate and normalize the bridge URL; only loopback http:// is allowed."""

    raw = str(base_url or "").strip()
    if not raw:
        raise ValueError("player_client.base_url 未配置")
    parts = urlsplit(raw)
    if parts.scheme != "http":
        raise ValueError("player_client.base_url 只支持 http（本机 MCC 桥接）")
    if parts.username or parts.password:
        raise ValueError("player_client.base_url 不能包含用户名或密码")
    host = (parts.hostname or "").lower()
    if host not in LOOPBACK_HOSTS:
        raise ValueError("player_client.base_url 必须是本机回环地址（127.0.0.1 / localhost / ::1）")
    if parts.path not in ("", "/"):
        raise ValueError("player_client.base_url 不能带路径")
    if parts.query or parts.fragment:
        raise ValueError("player_client.base_url 不能带查询参数")
    port = parts.port
    if port is None or not (1 <= port <= 65535):
        raise ValueError("player_client.base_url 需要显式端口（1–65535）")
    display_host = f"[{host}]" if ":" in host else host
    return f"http://{display_host}:{port}"


class MccBridgeClient:
    """Minimal async HTTP client for the MCC remote bridge (loopback only)."""

    def __init__(self, base_url: str, timeout_seconds: float = 5.0):
        self.base_url = normalize_base_url(base_url)
        parts = urlsplit(self.base_url)
        self._host = parts.hostname or "127.0.0.1"
        self._port = int(parts.port or 0)
        self.timeout_seconds = float(timeout_seconds)

    # ------------------------------------------------------------------ transport
    def _request_sync(
        self, method: str, path: str, payload: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        conn = http.client.HTTPConnection(self._host, self._port, timeout=timeout)
        try:
            try:
                conn.connect()
            except (OSError, http.client.HTTPException) as exc:
                # 连接阶段失败（拒绝连接 / 连接超时 / 端口关闭）都属于“不可达”，
                # 与“已连上但响应超时”（写入结果可能未知）区分开。
                raise PlayerClientUnavailable(f"MCC 桥接不可达：{exc}") from exc
            body = None
            headers = {"Accept": "application/json"}
            if payload is not None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = "application/json"
            try:
                conn.request(method, path, body=body, headers=headers)
                resp = conn.getresponse()
                data = resp.read()
            except socket.timeout as exc:
                raise PlayerClientTimeout(f"MCC 桥接请求超时：{path}") from exc
            except (ConnectionError, OSError, http.client.HTTPException) as exc:
                raise PlayerClientUnavailable(f"MCC 桥接连接中断：{exc}") from exc
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        text = data.decode("utf-8", errors="replace").strip()
        try:
            parsed = json.loads(text) if text else {}
        except json.JSONDecodeError as exc:
            raise PlayerClientError(f"MCC 桥接返回非 JSON（HTTP {resp.status}）") from exc
        if not isinstance(parsed, dict):
            raise PlayerClientError("MCC 桥接返回了无法识别的结果")
        if resp.status >= 400:
            message = str(parsed.get("error") or parsed.get("message") or f"HTTP {resp.status}")
            raise PlayerClientError(message)
        if parsed.get("ok") is False:
            raise PlayerClientError(str(parsed.get("error") or "MCC 桥接返回失败"))
        return parsed

    async def _request(
        self, method: str, path: str, payload: dict[str, Any] | None = None, *, timeout: float | None = None
    ) -> dict[str, Any]:
        limit = float(self.timeout_seconds if timeout is None else timeout)
        return await asyncio.to_thread(self._request_sync, method, path, payload, limit)

    # ------------------------------------------------------------------ whitelisted routes
    async def health(self) -> dict[str, Any]:
        return await self._request("GET", "/health")

    async def status(self) -> dict[str, Any]:
        return await self._request("GET", "/status")

    async def inventory(self) -> dict[str, Any]:
        return await self._request("GET", "/inventory")

    async def chat(self, message: str) -> dict[str, Any]:
        return await self._request("POST", "/chat", {"message": str(message)})

    async def respawn(self) -> dict[str, Any]:
        """Ask MCC to respawn the dead character at its spawn point."""

        return await self._request("POST", "/respawn", {})

    async def nav(
        self, x: float, y: float, z: float, *, range_radius: int = 1, timeout: float = 65.0
    ) -> dict[str, Any]:
        """Ask MCC to path-find to ``(x, y, z)``.

        The bridge awaits navigation until arrival/failure (or HTTP timeout,
        after which MCC may keep walking because it has no cancel route yet).
        """

        payload: dict[str, Any] = {"x": float(x), "y": float(y), "z": float(z)}
        if int(range_radius) > 0:
            payload["range"] = int(range_radius)
        return await self._request("POST", "/nav", payload, timeout=timeout)


def self_position(status: dict[str, Any]) -> tuple[float, float, float] | None:
    """Extract ``self.position`` as a numeric triple, or ``None`` if absent."""

    if not isinstance(status, dict):
        return None
    me = status.get("self")
    if not isinstance(me, dict):
        return None
    pos = me.get("position")
    if not isinstance(pos, dict):
        return None
    try:
        return float(pos["x"]), float(pos["y"]), float(pos["z"])
    except (KeyError, TypeError, ValueError):
        return None


def distance(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return ((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2) ** 0.5
