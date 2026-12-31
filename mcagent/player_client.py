"""Local player-character client adapter for mono's in-game body (U06 / G01–G08).

The plugin talks only to a loopback HTTP endpoint owned by a local process
(default ``http://127.0.0.1:8765``).  Two backends are selectable by
``player_client.backend`` (ADR 0001):

* ``mcagent-body`` (default / primary): the mineflayer sidecar in the root
  repository.  Whitelisted routes: ``GET /health``, ``GET /status``,
  ``POST /chat``, ``POST /move``, ``POST /stop``, ``POST /quit``,
  ``POST /login`` and the smoke-verified L1 routes.  Routes not implemented
  yet are not exposed here; callers must not treat them as available.
* ``mcc`` (frozen fallback): the MCC ``mcc-remote-bridge`` plugin.  Only the
  original whitelist is exposed: ``/health``, ``/status``, ``/inventory``,
  ``/chat`` and ``/nav``.

Neither backend exposes ``/command``, ``/host`` or arbitrary paths: the
character never gets a general host/console/command channel (SPEC G10).
"""

from __future__ import annotations

import asyncio
import http.client
import json
import socket
from typing import Any
from urllib.parse import urlsplit

# Hosts the game control API is allowed to live on.  The backends bind
# 127.0.0.1 by default; anything non-loopback would expose the character
# control interface to the network and is rejected fail-closed.
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

BACKEND_BODY = "mcagent-body"
BACKEND_MCC = "mcc"
BACKENDS = (BACKEND_BODY, BACKEND_MCC)


class PlayerClientError(RuntimeError):
    """Backend call failed or returned an unusable response."""


class PlayerClientTimeout(PlayerClientError):
    """Backend call did not answer in time (write state may be unknown)."""


class PlayerClientUnavailable(PlayerClientError):
    """Backend is unreachable (connection refused / reset)."""


def _unwrap_write(response: Any) -> Any:
    """L1 写路由统一回执 {ok, reason, state}：取出 state 保持旧字段形状。"""
    if isinstance(response, dict) and response.get("ok") is True and isinstance(response.get("state"), dict):
        return response["state"]
    return response


def normalize_base_url(base_url: str) -> str:
    """Validate and normalize the backend URL; only loopback http:// is allowed."""

    raw = str(base_url or "").strip()
    if not raw:
        raise ValueError("player_client.base_url 未配置")
    parts = urlsplit(raw)
    if parts.scheme != "http":
        raise ValueError("player_client.base_url 只支持 http（本机回环执行后端）")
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


class _LoopbackClient:
    """Shared loopback HTTP transport for the selectable player backends.

    Subclasses only add whitelisted route methods; they never accept a raw
    path or command from callers.
    """

    def __init__(self, base_url: str, timeout_seconds: float = 5.0, max_inflight: int | None = None):
        self.base_url = normalize_base_url(base_url)
        parts = urlsplit(self.base_url)
        self._host = parts.hostname or "127.0.0.1"
        self._port = int(parts.port or 0)
        self.timeout_seconds = float(timeout_seconds)
        self._max_inflight = int(max_inflight) if isinstance(max_inflight, int) and max_inflight > 0 else None
        self._inflight_sem: asyncio.Semaphore | None = None
        self._inflight_loop: asyncio.AbstractEventLoop | None = None

    def _inflight_semaphore(self) -> asyncio.Semaphore | None:
        if self._max_inflight is None:
            return None
        loop = asyncio.get_running_loop()
        if self._inflight_sem is None or self._inflight_loop is not loop:
            self._inflight_sem = asyncio.Semaphore(self._max_inflight)
            self._inflight_loop = loop
        return self._inflight_sem

    # ------------------------------------------------------------------ transport
    def _request_sync(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None,
        timeout: float,
        *,
        raise_on_error: bool = True,
    ) -> dict[str, Any]:
        conn = http.client.HTTPConnection(self._host, self._port, timeout=timeout)
        try:
            try:
                conn.connect()
            except (OSError, http.client.HTTPException) as exc:
                # 连接阶段失败（拒绝连接 / 连接超时 / 端口关闭）都属于“不可达”，
                # 与“已连上但响应超时”（写入结果可能未知）区分开。
                raise PlayerClientUnavailable(f"角色执行后端不可达：{exc}") from exc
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
                raise PlayerClientTimeout(f"角色执行后端请求超时：{path}") from exc
            except (ConnectionError, OSError, http.client.HTTPException) as exc:
                raise PlayerClientUnavailable(f"角色执行后端连接中断：{exc}") from exc
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        text = data.decode("utf-8", errors="replace").strip()
        try:
            parsed = json.loads(text) if text else {}
        except json.JSONDecodeError as exc:
            raise PlayerClientError(f"角色执行后端返回非 JSON（HTTP {resp.status}）") from exc
        if not isinstance(parsed, dict):
            raise PlayerClientError("角色执行后端返回了无法识别的结果")
        if resp.status >= 400:
            message = str(parsed.get("error") or parsed.get("message") or f"HTTP {resp.status}")
            if message == "busy" and isinstance(parsed.get("active"), dict):
                active = parsed["active"]
                task_name = str(active.get("task") or "未知任务")
                run_id = active.get("run_id")
                if parsed.get("reason") == "write_in_progress":
                    message = f"角色正在做单步动作 {task_name}，等它结束或叫停后再试"
                elif parsed.get("reason") == "self_defense_paused":
                    message = f"身体正被自保反射占用（任务 {task_name} 暂停中），稍后或自保结束后再试"
                else:
                    suffix = f"（run_id={run_id}）" if run_id else ""
                    message = f"身体正被任务 {task_name}{suffix} 占用，请稍后再试或先取消该任务"
            raise PlayerClientError(message)
        if parsed.get("ok") is False and raise_on_error:
            raise PlayerClientError(str(parsed.get("error") or "角色执行后端返回失败"))
        return parsed

    async def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
        raise_on_error: bool = True,
    ) -> dict[str, Any]:
        limit = float(self.timeout_seconds if timeout is None else timeout)
        sem = self._inflight_semaphore()
        if sem is None:
            return await asyncio.to_thread(
                self._request_sync, method, path, payload, limit, raise_on_error=raise_on_error
            )
        async with sem:
            return await asyncio.to_thread(
                self._request_sync, method, path, payload, limit, raise_on_error=raise_on_error
            )

    async def health(self) -> dict[str, Any]:
        return await self._request("GET", "/health")

    async def status(self) -> dict[str, Any]:
        return await self._request("GET", "/status")


class MccBridgeClient(_LoopbackClient):
    """Minimal async client for the frozen MCC remote bridge (fallback backend)."""

    async def inventory(self) -> dict[str, Any]:
        return await self._request("GET", "/inventory")

    async def chat(self, message: str) -> dict[str, Any]:
        return await self._request("POST", "/chat", {"message": str(message)})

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


class McagentBodyClient(_LoopbackClient):
    """Minimal async client for the ``mcagent-body`` mineflayer sidecar (primary).

    Route set is the ADR 0001 Phase 2 whitelist only.  ``/inventory`` or other
    L1 routes are intentionally absent until the sidecar implements and is
    smoke-verified for them.
    """

    async def chat(self, message: str, request_id: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"text": str(message)}
        if request_id:
            payload["request_id"] = str(request_id)
        return await self._request("POST", "/chat", payload)

    async def move(
        self,
        x: float,
        y: float,
        z: float,
        *,
        range_radius: int = 1,
        timeout_ms: int = 20000,
        request_id: str | None = None,
        timeout: float | None = None,
        sneak: bool = False,
    ) -> dict[str, Any]:
        """Ask the sidecar to path-find to ``(x, y, z)``.

        The HTTP call blocks until arrival / stop / timeout (or disconnect).
        ``timeout`` bounds the HTTP wait; by default it leaves 5 s slack on
        top of the sidecar-side ``timeout_ms``.  Write calls are sent once;
        after a timeout the caller re-checks ``/status`` instead of resending.
        """

        payload: dict[str, Any] = {
            "x": float(x),
            "y": float(y),
            "z": float(z),
            "range": int(range_radius),
            "timeout_ms": int(timeout_ms),
        }
        if request_id:
            payload["request_id"] = str(request_id)
        if sneak:
            payload["sneak"] = True
        http_timeout = float(timeout) if timeout is not None else max(
            self.timeout_seconds, int(timeout_ms) / 1000.0 + 5.0
        )
        return _unwrap_write(await self._request("POST", "/move", payload, timeout=http_timeout))

    async def turn(self, x: float, y: float, z: float) -> dict[str, Any]:
        return _unwrap_write(await self._request("POST", "/turn", {"x": float(x), "y": float(y), "z": float(z)}))

    async def walk_through_door(
        self,
        x: float,
        y: float,
        z: float,
        to_x: float,
        to_y: float,
        to_z: float,
        *,
        timeout_ms: int = 4000,
        request_id: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Open one authorized door block and walk straight through it to ``(to_x,to_y,to_z)``."""
        payload: dict[str, Any] = {
            "x": int(float(x)), "y": int(float(y)), "z": int(float(z)),
            "to_x": float(to_x), "to_y": float(to_y), "to_z": float(to_z),
            "timeout_ms": int(timeout_ms),
        }
        if request_id:
            payload["request_id"] = str(request_id)
        http_timeout = float(timeout) if timeout is not None else max(
            self.timeout_seconds, int(timeout_ms) / 1000.0 + 5.0
        )
        return _unwrap_write(await self._request("POST", "/walk_through_door", payload, timeout=http_timeout))

    async def swim(
        self,
        x: float,
        y: float,
        z: float,
        *,
        range_radius: int = 1,
        timeout_ms: int = 20000,
        request_id: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Ask the sidecar to swim to ``(x, y, z)`` with deterministic controls."""
        payload: dict[str, Any] = {
            "x": float(x),
            "y": float(y),
            "z": float(z),
            "range": int(range_radius),
            "timeout_ms": int(timeout_ms),
        }
        if request_id:
            payload["request_id"] = str(request_id)
        http_timeout = float(timeout) if timeout is not None else max(
            self.timeout_seconds, int(timeout_ms) / 1000.0 + 5.0
        )
        return _unwrap_write(await self._request("POST", "/swim", payload, timeout=http_timeout))

    async def shield(self, hold_ms: int = 1200, offhand: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {"hold_ms": int(hold_ms)}
        if offhand:
            payload["offhand"] = True
        return _unwrap_write(await self._request("POST", "/shield", payload, timeout=max(self.timeout_seconds, int(hold_ms) / 1000.0 + 5.0)))

    async def stop(self, request_id: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if request_id:
            payload["request_id"] = str(request_id)
        return await self._request("POST", "/stop", payload)

    async def quit(self) -> dict[str, Any]:
        """手动退出角色：进入 ``state=quit`` 且不自动重连。"""

        return await self._request("POST", "/quit", {})

    async def login(self) -> dict[str, Any]:
        """把手动退出的角色重新上线（仅侧车 ``state=quit`` 时生效）。"""

        return await self._request("POST", "/login", {})

    # ---------------------------------------------------------------- L1 routes
    # 以下路由仅在 sidecar 实现并经实机冒烟后由 skills 暴露给 LLM；未冒烟前不新增。
    async def inventory(self) -> dict[str, Any]:
        return await self._request("GET", "/inventory")

    async def sort_inventory(self) -> dict[str, Any]:
        return _unwrap_write(await self._request("POST", "/sort", {}))

    async def equip(self, item: str, destination: str = "hand") -> dict[str, Any]:
        return _unwrap_write(await self._request("POST", "/equip", {"item": str(item), "destination": str(destination)}))

    async def toss(self, item: str, count: int) -> dict[str, Any]:
        return _unwrap_write(await self._request("POST", "/toss", {"item": str(item), "count": int(count)}))

    async def eat(self, item: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if item:
            payload["item"] = str(item)
        return _unwrap_write(await self._request("POST", "/eat", payload))

    async def interact(self, x: float, y: float, z: float) -> dict[str, Any]:
        return _unwrap_write(await self._request("POST", "/interact", {"x": float(x), "y": float(y), "z": float(z)}))

    async def follow(
        self,
        player: str,
        *,
        range_radius: int = 2,
        timeout_ms: int = 60000,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Start dynamic following (returns immediately; ``/status`` shows motion)."""

        payload: dict[str, Any] = {
            "player": str(player),
            "range": int(range_radius),
            "timeout_ms": int(timeout_ms),
        }
        if request_id:
            payload["request_id"] = str(request_id)
        return _unwrap_write(await self._request("POST", "/follow", payload))

    async def flee(self, *, timeout_ms: int = 5000, request_id: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"timeout_ms": int(timeout_ms)}
        if request_id:
            payload["request_id"] = str(request_id)
        http_timeout = max(self.timeout_seconds, int(timeout_ms) / 1000.0 + 5.0)
        return _unwrap_write(await self._request("POST", "/flee", payload, timeout=http_timeout))

    # ---------------------------------------------------------------- task routes (T3)
    # 任务由 sidecar TaskKernel 执行；Python 只提交已注册任务名与语义参数并查询/取消。
    async def task_catalog(self) -> dict[str, Any]:
        return await self._request("GET", "/tasks/catalog")

    async def task_run(
        self,
        *,
        run_id: str,
        task: str,
        params: dict[str, Any] | None = None,
        scope: dict[str, Any] | None = None,
        priority: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "run_id": str(run_id),
            "task": str(task),
            "params": dict(params or {}),
        }
        if scope:
            payload["scope"] = scope
        if priority is not None:
            payload["priority"] = int(priority)
        return await self._request("POST", "/tasks/run", payload)

    async def task_status(self) -> dict[str, Any]:
        return await self._request("GET", "/tasks/status")

    async def storage_ledger(self, category: str | None = None) -> dict[str, Any]:
        path = "/storage/ledger"
        if category:
            path = f"{path}?category={category}"
        return await self._request("GET", path)

    async def task_cancel(self, run_id: str, reason: str = "cancelled") -> dict[str, Any]:
        payload = {"run_id": str(run_id), "reason": str(reason)}
        return await self._request("POST", "/tasks/cancel", payload)

    # ---------------------------------------------------------------- L2 routes (ADR 0002)
    # L2 基本动作（人类底层步骤）由 sidecar 执行；Python 只转发语义参数并在 skills 层做授权范围解析。
    async def l2_actions(self) -> dict[str, Any]:
        return await self._request("GET", "/l2/actions")

    async def l2_run(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        scope: dict[str, Any] | None = None,
        timeout_ms: int | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Run one L2 action; returns its receipt (``ok: false`` is a normal outcome)."""

        payload: dict[str, Any] = {"action": str(action), "params": dict(params or {})}
        if scope:
            payload["scope"] = scope
        if timeout_ms is not None:
            payload["timeout_ms"] = int(timeout_ms)
        http_timeout = float(timeout) if timeout is not None else max(
            self.timeout_seconds, int(timeout_ms or 0) / 1000.0 + 5.0
        )
        return await self._request(
            "POST", "/l2/run", payload, timeout=http_timeout, raise_on_error=False
        )


def create_player_client(config: Any, *, max_inflight: int | None = None) -> _LoopbackClient:
    """Build the configured backend client from ``PlayerClientConfig``.

    ``config.backend`` selects ``mcagent-body`` (primary) or ``mcc``
    (frozen fallback).  Unknown values are rejected fail-closed.
    """

    backend = str(getattr(config, "backend", BACKEND_BODY) or BACKEND_BODY).strip().lower()
    base_url = str(getattr(config, "base_url", "") or "")
    timeout_seconds = float(getattr(config, "timeout_seconds", 5.0))
    if backend == BACKEND_BODY:
        return McagentBodyClient(base_url, timeout_seconds=timeout_seconds, max_inflight=max_inflight)
    if backend == BACKEND_MCC:
        return MccBridgeClient(base_url, timeout_seconds=timeout_seconds, max_inflight=max_inflight)
    raise ValueError(f"未知的 player_client.backend：{backend}（只支持 mcagent-body 或 mcc）")


def connection_state(status: dict[str, Any]) -> str:
    """Classify connection status across backends.

    Returns one of ``connected`` / ``connecting`` / ``manual_exit`` /
    ``disconnected`` / ``unknown``.  A deliberate manual exit is kept distinct
    from an unexpected disconnect (U06 / G08: after manual exit, no reconnect
    for 60 s; after accidental disconnect the character must come back).
    """

    if not isinstance(status, dict):
        return "unknown"
    # mcagent-body: state = idle|connecting|connected|disconnected|quit
    if "state" in status:
        state = str(status.get("state") or "").lower()
        if status.get("manual_exit") is True or state == "quit":
            return "manual_exit"
        if state == "connected" and status.get("connected") is not False:
            return "connected"
        if state == "connecting":
            return "connecting"
        if state in {"disconnected", "idle"}:
            return "disconnected"
        return "unknown"
    # MCC bridge: client_status = Connected|Disconnected|...
    if "client_status" in status:
        client_status = str(status.get("client_status") or "").lower()
        if client_status == "connected":
            return "connected"
        if client_status in {"disconnected", "connecting"}:
            return "disconnected" if client_status == "disconnected" else "connecting"
        return "unknown"
    if isinstance(status.get("connected"), bool):
        return "connected" if status["connected"] else "disconnected"
    return "unknown"


def self_position(status: dict[str, Any]) -> tuple[float, float, float] | None:
    """Extract the character position as ``(x, y, z)`` from either backend shape."""

    if not isinstance(status, dict):
        return None
    me = status.get("self")
    if not isinstance(me, dict):
        return None
    pos: Any = me
    if isinstance(me.get("position"), dict):
        pos = me["position"]
    try:
        return float(pos["x"]), float(pos["y"]), float(pos["z"])
    except (KeyError, TypeError, ValueError):
        return None


def distance(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return ((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2) ** 0.5
