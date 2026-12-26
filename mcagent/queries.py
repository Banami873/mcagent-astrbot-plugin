"""Server queries with requester/role-based field trimming (U01 / G02d / G11).

Private fields (coordinates, inventory) are only returned to the owner of that
character or an admin. Public listings carry no private fields. Missing live
data is reported as unknown, never filled from stale assumptions.
"""

from __future__ import annotations

import json
import math
from typing import Any

PUBLIC_PLAYER_FIELDS = ("name", "is_bot", "online")

# 协议里的 is_bot 指 identity.mono_players 名单中的角色，也就是 mono 自己的游戏化身；
# LLM 曾把 is_bot=true 误读成“别的假人”，所以工具输出必须明确说明这是“你自己”。
SELF_ROLE_NOTE = "is_bot=true 的玩家就是你自己在游戏中的角色（mono 的化身），不是假人，也不是其他玩家"


def format_status_for_llm(raw: Any) -> str:
    if not isinstance(raw, dict):
        return str(raw)
    bots = [str(b) for b in (raw.get("bots") or [])]
    lines = [
        f"服务器：{raw.get('server_name', '')}（节点 {raw.get('node_id', '')}）",
        f"版本：{raw.get('mc_version', '')}（模组 {raw.get('mod_version', '')}）",
        f"在线：{raw.get('players_online', 0)}/{raw.get('max_players', 0)}"
        f"｜TPS：{raw.get('tps')}｜运行：{raw.get('uptime_seconds', 0)} 秒",
    ]
    if bots:
        lines.append(f"你自己在游戏中的角色：{'、'.join(bots)}（{SELF_ROLE_NOTE}）")
    else:
        lines.append("你自己在游戏中的角色：当前不在线")
    return "\n".join(lines)


def format_position(pos: Any) -> str:
    """Format an ``{x,y,z}`` position as ``(x, y, z)``; empty when missing/invalid."""
    if not isinstance(pos, dict):
        return ""
    try:
        x, y, z = float(pos["x"]), float(pos["y"]), float(pos["z"])
    except (KeyError, TypeError, ValueError):
        return ""
    if not all(math.isfinite(v) for v in (x, y, z)):
        return ""
    return f"({x:.2f}, {y:.2f}, {z:.2f})"


def format_players_for_llm(raw: Any) -> str:
    players = raw.get("players") if isinstance(raw, dict) else raw
    if not isinstance(players, list):
        return str(raw)
    if not players:
        return "当前没有玩家在线（包括你自己的角色也不在线）"
    lines = ["在线玩家："]
    for p in players:
        if not isinstance(p, dict):
            continue
        name = str(p.get("name", ""))
        tag = (
            f"你自己在游戏中的角色（{SELF_ROLE_NOTE}）"
            if p.get("is_bot")
            else "真人玩家"
        )
        extra = []
        position = format_position(p.get("position"))
        if position:
            extra.append(f"位置={position}")
        if p.get("ping") is not None:
            extra.append(f"ping={p.get('ping')}")
        if p.get("dimension"):
            extra.append(f"维度={p.get('dimension')}")
        suffix = f"；{'，'.join(extra)}" if extra else ""
        lines.append(f"- {name}：{tag}{suffix}")
    if len(lines) == 1:
        return "当前没有可识别的玩家"
    return "\n".join(lines)


def format_player_for_llm(raw: Any) -> str:
    if not isinstance(raw, dict):
        return str(raw)
    text = json.dumps(raw, ensure_ascii=False)
    if raw.get("is_bot"):
        name = str(raw.get("name", ""))
        return f"注意：{name} 是你自己在游戏中的角色（{SELF_ROLE_NOTE}）。\n{text}"
    return text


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
