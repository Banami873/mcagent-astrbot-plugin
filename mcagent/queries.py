"""Server queries with requester/role-based field trimming (U01 / G02d / G11).

Private fields (coordinates, inventory) are only returned to the owner of that
character or an admin. Public listings carry no private fields. Missing live
data is reported as unknown, never filled from stale assumptions.
"""

from __future__ import annotations

from typing import Any

PUBLIC_PLAYER_FIELDS = ("name", "is_bot", "online")


class QueryService:
    def __init__(self, link: Any):
        self.link = link

    async def _request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        return await self.link.request(method, params or {}, timeout=5.0)

    async def status_public(self) -> dict[str, Any]:
        if not self.link.is_connected():
            return {"connected": False, "note": "服务器未连接，状态未知"}
        try:
            raw = await self._request("status.get")
        except Exception:  # noqa: BLE001
            return {"connected": False, "note": "状态查询失败，当前状态未知"}
        if not isinstance(raw, dict):
            return {"connected": True, "note": "状态未知"}
        return {
            "connected": True,
            "node_id": raw.get("node_id", ""),
            "server_name": raw.get("server_name", ""),
            "mc_version": raw.get("mc_version", ""),
            "players_online": raw.get("players_online", 0),
            "max_players": raw.get("max_players", 0),
            "tps": raw.get("tps"),
            "bots": list(raw.get("bots") or []),
        }

    async def players_public(self) -> dict[str, Any]:
        if not self.link.is_connected():
            return {"connected": False, "total": 0, "real_players": 0, "mono_players": 0, "players": []}
        try:
            raw = await self._request("players.list")
        except Exception:  # noqa: BLE001
            return {"connected": False, "total": 0, "real_players": 0, "mono_players": 0, "players": []}
        players = raw.get("players", []) if isinstance(raw, dict) else []
        public = []
        real = mono = 0
        for p in players:
            if not isinstance(p, dict):
                continue
            is_bot = bool(p.get("is_bot"))
            if is_bot:
                mono += 1
            else:
                real += 1
            public.append({"name": str(p.get("name", "")), "is_bot": is_bot, "online": True})
        return {
            "connected": True,
            "total": len(public),
            "real_players": real,
            "mono_players": mono,
            "players": public,
        }

    async def player_detail(
        self,
        target: str,
        *,
        viewer_role: str = "member",
        viewer_names: list[str] | tuple[str, ...] = (),
    ) -> dict[str, Any]:
        name = str(target or "").strip()
        if not name:
            return {"found": False, "note": "缺少玩家名"}
        if not self.link.is_connected():
            return {"name": name, "found": False, "note": "服务器未连接，无法确认；不提供离线快照"}
        try:
            raw = await self._request("player.get", {"player": name})
        except Exception:  # noqa: BLE001
            return {
                "name": name,
                "found": False,
                "note": "该玩家当前不在线或查询失败；不提供离线快照，最后状态时间未知",
            }
        if not isinstance(raw, dict):
            return {"name": name, "found": False, "note": "查询结果无法识别；不提供离线快照"}
        result: dict[str, Any] = {
            "name": raw.get("name", name),
            "found": True,
            "online": True,
            "is_bot": bool(raw.get("is_bot")),
        }
        allowed = viewer_role == "admin" or any(
            str(v).lower() == str(result["name"]).lower() for v in viewer_names
        )
        if allowed:
            result["health"] = raw.get("health")
            result["food"] = raw.get("food")
            result["game_mode"] = raw.get("game_mode")
            result["dimension"] = raw.get("dimension")
            result["position"] = raw.get("position")
            result["inventory"] = raw.get("inventory", [])
        return result
