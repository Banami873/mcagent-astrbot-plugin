"""High-level player skills for mono's in-game body (G01 / G08 / G12, ADR 0001 §2.3).

This module is glue only: every movement, chat or stop is delegated to the
configured ``player_client`` backend (``mcagent-body`` sidecar) and every
world-touching action goes through the single ``TaskManager`` state machine.
No protocol/action engine lives here.

Skills implemented so far only use the Phase 2 whitelist that has been
smoke-verified through Gate 0: ``status`` / ``say`` / ``move`` / ``stop``.
L1 routes (inventory / eat / equip / interact / follow / flee / screenshot)
are added only after the sidecar implements and smoke-verifies each route.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
import uuid
from typing import Any, Callable, Awaitable

from .combo import expand_template, templates_text
from .goals import validate_plan
from .labels import status_label, task_label, tool_label
from .link.server import LinkRemoteError, LinkTimeout
from .notifications import blocked_summary, translate_reason
from .places import format_places_for_llm, merge_places, place_line
from .player_client import (
    PlayerClientError,
    PlayerClientTimeout,
    PlayerClientUnavailable,
    connection_state,
    distance,
    self_position,
)
from .tasks import ACTIVE_STATUSES, TaskManager

SKILL_VERSIONS = {
    "status": "character.status@1",
    "say": "character.say@1",
    "move": "character.move@1",
    "stop": "character.stop@1",
    "turn": "character.turn@1",
    "swim": "character.swim@1",
    "shield": "character.shield@1",
    "commission": "character.commission@1",
    "inventory": "character.inventory@1",
    "sort_inventory": "character.inventory.sort@1",
    "equip": "character.equip@1",
    "toss": "character.toss@1",
    "eat": "character.eat@1",
    "interact": "character.interact@1",
    "follow": "character.follow@1",
    "flee": "character.flee@1",
    "offline": "character.offline@1",
    "online": "character.online@1",
    "task": "character.task@1",
    "task_status": "character.task.status@1",
    "l2": "character.l2@1",
}
TASK_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*$")
SKILLS = tuple(SKILL_VERSIONS.values())
EQUIP_DESTINATIONS = ("hand", "head", "torso", "legs", "feet", "offhand")
WAKE_CONNECT_TIMEOUT_SECONDS = 15.0
_L2_DEFAULT_TIMEOUT_MS = 60000
_L2_BLOCK_SCOPE_ACTIONS = ("dig_block", "place_block", "open")
_L2_MUTATING_ACTIONS = frozenset({"dig_block", "place_block", "take", "put", "craft", "equip", "eat"})
STATE_LABELS = {
    "connected": "在线",
    "connecting": "连接中",
    "manual_exit": "已主动下线",
    "disconnected": "已断线（会自动重连）",
    "unknown": "状态未知",
}

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_COORD_SPLIT_RE = re.compile(r"[,\s]+")

_INTERNAL_NOTE = "（内部提示：对玩家请用自然的话说，不要原样念参数名、任务名或错误码。）"
_SETTLED_STATUSES = ("completed", "failed", "stopped", "rejected", "missing_skill")


def _plain_error(text: Any) -> str:
    message = str(text or "").strip()
    if message.startswith("拒绝："):
        message = message[3:].strip()
    if not message:
        return "没做成"
    if message.startswith("没做成"):
        return message
    return f"没做成：{message}"


def _progress_text(progress: Any) -> str:
    if not isinstance(progress, dict):
        return ""
    parts: list[str] = []
    mined = progress.get("mined")
    target = progress.get("target")
    if isinstance(mined, int) and not isinstance(mined, bool) and isinstance(target, int) and not isinstance(target, bool):
        parts.append(f"挖了 {mined}/{target} 块")
    cut = progress.get("cut")
    filled = progress.get("filled")
    if isinstance(cut, int) and not isinstance(cut, bool):
        piece = f"挖了 {cut} 格"
        if isinstance(filled, int) and not isinstance(filled, bool):
            piece += f"、填了 {filled} 格"
        parts.append(piece)
    elif isinstance(filled, int) and not isinstance(filled, bool):
        parts.append(f"填了 {filled} 格")
    return "，".join(parts)


def region_parts(regions: Any) -> list[str]:
    """把已登记区域渲染成“名称（x..，y..，z..）”片段，供任务目录与快照共用。"""

    parts: list[str] = []
    for r in list(regions or []):
        if not isinstance(r, dict) or not r.get("name"):
            continue
        lo = r.get("min") if isinstance(r.get("min"), dict) else {}
        hi = r.get("max") if isinstance(r.get("max"), dict) else {}
        try:
            parts.append(
                f"{r['name']}（x {float(lo['x']):g}..{float(hi['x']):g}，"
                f"y {float(lo['y']):g}..{float(hi['y']):g}，z {float(lo['z']):g}..{float(hi['z']):g}）"
            )
        except (KeyError, TypeError, ValueError):
            parts.append(str(r["name"]))
    return parts


def _coord_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _parse_coord_vec(raw: Any) -> tuple[float, float, float] | None:
    """Parse ``[x,y,z]`` / ``{x,y,z}`` / ``"x,y,z"`` into a finite 3-tuple."""
    if isinstance(raw, str):
        parts = [p for p in _COORD_SPLIT_RE.split(raw.strip()) if p]
        if len(parts) != 3:
            return None
        try:
            values = tuple(float(p) for p in parts)
        except ValueError:
            return None
        return values if all(math.isfinite(v) for v in values) else None  # type: ignore[return-value]
    if isinstance(raw, (list, tuple)) and len(raw) == 3:
        values = tuple(_coord_number(v) for v in raw)
        if any(v is None for v in values):
            return None
        return values  # type: ignore[return-value]
    if isinstance(raw, dict):
        values = tuple(_coord_number(raw.get(k)) for k in ("x", "y", "z"))
        if any(v is None for v in values):
            return None
        return values  # type: ignore[return-value]
    return None


def _region_box(
    a: tuple[float, float, float], b: tuple[float, float, float]
) -> dict[str, dict[str, float]]:
    return {
        "min": {"x": min(a[0], b[0]), "y": min(a[1], b[1]), "z": min(a[2], b[2])},
        "max": {"x": max(a[0], b[0]), "y": max(a[1], b[1]), "z": max(a[2], b[2])},
    }


def _parse_region_coords(raw: Any) -> tuple[dict[str, dict[str, float]] | None, str | None]:
    """Parse a coordinate region spec into ``{min:{x,y,z}, max:{x,y,z}}``."""
    if isinstance(raw, str):
        parts = [p for p in _COORD_SPLIT_RE.split(raw.strip()) if p]
        if len(parts) != 6:
            return None, "region 坐标字符串格式应为 x1,y1,z1,x2,y2,z2"
        try:
            values = [float(p) for p in parts]
        except ValueError:
            return None, "region 坐标必须是数字"
        if not all(math.isfinite(v) for v in values):
            return None, "region 坐标必须是有限数字"
        return _region_box(tuple(values[:3]), tuple(values[3:])), None  # type: ignore[arg-type]
    if isinstance(raw, (list, tuple)) and len(raw) == 6:
        values = [_coord_number(v) for v in raw]
        if any(v is None for v in values):
            return None, "region 坐标必须是有限数字"
        return _region_box(tuple(values[:3]), tuple(values[3:])), None  # type: ignore[arg-type]
    if isinstance(raw, dict):
        if any(k in raw for k in ("min", "max", "from", "to")):
            a = _parse_coord_vec(raw.get("min", raw.get("from")))
            b = _parse_coord_vec(raw.get("max", raw.get("to")))
            if a is None or b is None:
                return None, "region.min/max 必须是 x,y,z 坐标"
            return _region_box(a, b), None
        if "center" in raw or "radius" in raw:
            center = _parse_coord_vec(raw.get("center"))
            radius = _coord_number(raw.get("radius"))
            if center is None or radius is None or radius <= 0 or radius > 64:
                return None, "region.center 必须是 x,y,z 坐标，radius 必须是 0–64 的正数"
            return _region_box(
                (center[0] - radius, center[1] - radius, center[2] - radius),
                (center[0] + radius, center[1] + radius, center[2] + radius),
            ), None
    return None, (
        "region 必须是已登记区域名，或坐标 {min:[x,y,z], max:[x,y,z]}、"
        '{center:[x,y,z], radius}、"x1,y1,z1,x2,y2,z2"'
    )


def _parse_place_coords(raw: Any) -> tuple[dict[str, Any] | None, str | None]:
    """Parse a coordinate place spec into ``{x,y,z,range}``."""
    values: list[Any] | None = None
    range_raw: Any = None
    if isinstance(raw, str):
        parts = [p for p in _COORD_SPLIT_RE.split(raw.strip()) if p]
        if len(parts) not in (3, 4):
            return None, "地点坐标字符串格式应为 x,y,z 或 x,y,z,range"
        try:
            numbers = [float(p) for p in parts]
        except ValueError:
            return None, "地点坐标必须是数字"
        if not all(math.isfinite(v) for v in numbers):
            return None, "地点坐标必须是有限数字"
        values = numbers[:3]
        if len(numbers) == 4:
            range_raw = numbers[3]
    elif isinstance(raw, (list, tuple)) and len(raw) in (3, 4):
        numbers = [_coord_number(v) for v in raw]
        if any(v is None for v in numbers):
            return None, "地点坐标必须是有限数字"
        values = numbers[:3]
        if len(numbers) == 4:
            range_raw = numbers[3]
    elif isinstance(raw, dict):
        numbers = [_coord_number(raw.get(k)) for k in ("x", "y", "z")]
        if any(v is None for v in numbers):
            return None, "地点坐标 {x,y,z} 必须是有限数字"
        values = numbers
        range_raw = raw.get("range")
    if values is None:
        return None, 'place 必须是已登记地点名，或坐标 {x,y,z,range}、[x,y,z]、"x,y,z"'
    if range_raw is None:
        range_value = 2
    else:
        number = _coord_number(range_raw)
        if number is None or not float(number).is_integer():
            return None, "place.range 必须是 1–64 的整数"
        range_value = int(number)
    if range_value < 1 or range_value > 64:
        return None, "place.range 必须是 1–64 的整数"
    return {"x": values[0], "y": values[1], "z": values[2], "range": range_value}, None


def clean_chat(text: Any, max_length: int = 256) -> str:
    """Strip control characters and clamp to the configured chat length."""

    value = "" if text is None else str(text)
    value = _CTRL_RE.sub(" ", value.replace("\r", " ").replace("\n", " ")).strip()
    if len(value) > max_length:
        value = value[:max_length]
    return value


def format_status(status: dict[str, Any]) -> str:
    """Render a backend ``/status`` response as a short Chinese fact sheet."""

    if not isinstance(status, dict):
        return "角色状态不可用"
    state = connection_state(status)
    labels = {
        "connected": "在线",
        "connecting": "连接中",
        "manual_exit": "已手动退出（不会自动重连）",
        "disconnected": "已断线（会自动重连）",
        "unknown": "状态未知",
    }
    lines = [f"角色状态：{labels.get(state, state)}"]
    me = status.get("self")
    if isinstance(me, dict):
        pos = me.get("position") if isinstance(me.get("position"), dict) else me
        try:
            lines.append(f"坐标：({float(pos['x']):.2f}, {float(pos['y']):.2f}, {float(pos['z']):.2f})")
        except (KeyError, TypeError, ValueError):
            pass
        parts = []
        if me.get("health") is not None:
            parts.append(f"生命 {me.get('health')}")
        if me.get("food") is not None:
            parts.append(f"饥饿 {me.get('food')}")
        if me.get("gamemode"):
            parts.append(f"模式 {me.get('gamemode')}")
        if parts:
            lines.append("，".join(parts))
        if me.get("on_ground") is False:
            lines.append("不在浮空平台上（可能悬空/下落中）")
    motion = status.get("motion")
    if isinstance(motion, dict) and motion.get("type") == "follow":
        dist = motion.get("distance")
        lines.append(
            f"正在跟随 {motion.get('player')}（距目标 {dist if dist is not None else '未知'} 格，"
            f"目标距离 {motion.get('range')} 格内视为跟上）"
        )
    elif isinstance(motion, dict):
        target = motion.get("target") or {}
        lines.append(
            f"进行中的移动：请求 {motion.get('request_id')} → ({target.get('x')}, {target.get('y')}, {target.get('z')})"
        )
    elif state == "connected":
        lines.append("当前没有进行中的移动")
    players = status.get("players")
    if isinstance(players, list):
        lines.append(f"附近/服务器可见玩家数：{len(players)}")
    if state == "disconnected" and status.get("disconnect_reason"):
        lines.append(f"断线原因：{status.get('disconnect_reason')}")
    if status.get("dead") is True:
        lines.append("已死亡：等待复活；复活后需重新核对位置与背包")
    deaths = status.get("death_count")
    if isinstance(deaths, int) and deaths > 0:
        death = status.get("last_death")
        where = ""
        if isinstance(death, dict):
            where = f" 于 ({death.get('x')}, {death.get('y')}, {death.get('z')})"
        lines.append(f"累计死亡 {deaths} 次，最近一次{where}")
    respawn = status.get("last_respawn")
    if isinstance(respawn, dict):
        lines.append(f"最近复活位置：({respawn.get('x')}, {respawn.get('y')}, {respawn.get('z')})")
    exit_at = status.get("last_exit_at")
    if state in ("manual_exit", "disconnected") and isinstance(exit_at, (int, float)) and exit_at > 0:
        try:
            stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(exit_at) / 1000.0))
        except (ValueError, OSError, OverflowError):
            stamp = ""
        if stamp:
            reason = status.get("last_exit_reason")
            tails = f"（原因：{reason}）" if reason else ""
            lines.append(f"最近退出时间：{stamp}{tails}")
    return "\n".join(lines)


def format_inventory(data: dict[str, Any]) -> str:
    """Render ``GET /inventory`` as a short Chinese item sheet (G04)."""

    if not isinstance(data, dict):
        return "背包信息不可用"
    items = data.get("items") if isinstance(data.get("items"), list) else []

    def _label(entry: Any) -> str:
        if not isinstance(entry, dict):
            return "无"
        return f"{entry.get('name')} ×{entry.get('count')}"

    lines = [f"背包共 {data.get('total_count', sum(int(i.get('count') or 0) for i in items if isinstance(i, dict)))} 件物品"]
    held = data.get("held_item")
    lines.append(f"主手：{_label(held)}" + (f"（快捷栏槽 {data.get('held_slot')}）" if data.get("held_slot") is not None else ""))
    equip = data.get("equipment") if isinstance(data.get("equipment"), dict) else {}
    lines.append(
        "装备：头 {} / 胸 {} / 腿 {} / 脚 {} / 副手 {}".format(
            _label(equip.get("head")), _label(equip.get("torso")), _label(equip.get("legs")),
            _label(equip.get("feet")), _label(equip.get("offhand")),
        )
    )
    if items:
        lines.append("物品：")
        for entry in items:
            if isinstance(entry, dict):
                lines.append(f"- {entry.get('name')} ×{entry.get('count')}（槽位 {entry.get('slot')}）")
    else:
        lines.append("物品：空")
    if data.get("food") is not None or data.get("health") is not None:
        lines.append(f"生命 {data.get('health')}，饥饿 {data.get('food')}")
    return "\n".join(lines)


# observe 文本的硬上限（HIGH-LEVEL-TOOLS-PLAN 第 4 节）：任意输入不超过 22 行、1200 字符。
OBSERVE_MAX_CHARS = 1200
OBSERVE_MAX_LINES = 22
OBSERVE_MAX_BLOCKS = 8
OBSERVE_MAX_ENTITIES = 8
OBSERVE_MAX_ITEMS = 12
OBSERVE_BLOCK_NAME_RE = re.compile(r"^[a-z0-9_]{1,64}$")
LANDMARK_LABELS = {
    "tree": "树",
    "iron_ore": "铁矿",
    "coal_ore": "煤矿",
    "water": "水",
    "crafting_table": "工作台",
    "furnace": "熔炉",
    "bed": "床",
    "chest": "箱子",
}


def format_observe_inventory(data: dict[str, Any], max_kinds: int = OBSERVE_MAX_ITEMS) -> list[str]:
    """Compact inventory lines for the observe text: one summary line plus up to ``max_kinds`` kinds."""

    if not isinstance(data, dict):
        return ["背包信息不可用"]
    raw_items = data.get("items") if isinstance(data.get("items"), list) else []
    items = [entry for entry in raw_items if isinstance(entry, dict)]

    def _label(entry: Any) -> str:
        if not isinstance(entry, dict):
            return "无"
        return f"{entry.get('name')} ×{entry.get('count')}"

    total = data.get("total_count")
    if total is None:
        total = sum(int(entry.get("count") or 0) for entry in items)
    held = data.get("held_item")
    held_text = _label(held) + (f"（快捷栏槽 {data.get('held_slot')}）" if data.get("held_slot") is not None else "")
    equip = data.get("equipment") if isinstance(data.get("equipment"), dict) else {}
    lines = [
        f"背包共 {total} 件物品；主手：{held_text}；装备：头 {_label(equip.get('head'))} / 胸 {_label(equip.get('torso'))}"
        f" / 腿 {_label(equip.get('legs'))} / 脚 {_label(equip.get('feet'))} / 副手 {_label(equip.get('offhand'))}"
    ]
    if items:
        shown = items[:max_kinds]
        parts = [f"{entry.get('name')} ×{entry.get('count')}" for entry in shown]
        tail = f"…共 {len(items)} 种" if len(items) > max_kinds else ""
        lines.append("物品：" + "、".join(parts) + tail)
    else:
        lines.append("物品：空")
    return lines


def clamp_observe_text(
    lines: list[str], max_lines: int = OBSERVE_MAX_LINES, max_chars: int = OBSERVE_MAX_CHARS
) -> str:
    """Hard caps for the observe text: at most ``max_lines`` lines and ``max_chars`` characters."""

    rows: list[str] = []
    for chunk in lines:
        rows.extend(str(chunk).split("\n"))
    if len(rows) > max_lines:
        rows = rows[: max_lines - 1] + ["…（内容超出行数上限，已截断）"]
    text = "\n".join(rows)
    if len(text) > max_chars:
        text = text[: max_chars - 1] + "…"
    return text


TASK_RESULT_MAX_CHARS = 900


def format_task_result_data(data: Any, reason: str = "") -> str:
    """把侧车任务结果里的结构化数据（勘察摘要、备货报价、缺口）转成给 LLM 的紧凑文本。"""

    if not isinstance(data, dict) or not data:
        return ""
    lines: list[str] = []
    water = data.get("water") if isinstance(data.get("water"), dict) else None
    if data.get("dry_run") is True:
        head = (
            f"勘察（未施工）：基准面 y={data.get('walking_y')}，待挖 {data.get('cut_cells')} 格，"
            f"待填 {data.get('fill_cells')} 格"
        )
        if water:
            head += f"，水格 {water.get('total', 0)}（最深 {water.get('max_depth', 0)} 格）"
        lines.append(head)
    # 后端待处理缺料请求的一行可播报摘要：优先输出，作为去重基准，避免与缺口/报价重复堆叠
    material = data.get("material_request") if isinstance(data.get("material_request"), dict) else None
    summary_raw = material.get("summary") if material else None
    summary = summary_raw.strip() if isinstance(summary_raw, str) else ""
    if summary:
        lines.append(summary)
    missing = data.get("missing")
    if isinstance(missing, list) and missing:
        parts: list[str] = []
        for item in missing:
            if not isinstance(item, dict):
                continue
            part = f"{item.get('item')} 缺 {item.get('shortfall')}（有 {item.get('have')}，需 {item.get('need')}）"
            if summary and part in summary:
                continue
            parts.append(part)
        if parts:
            lines.append("缺口：" + "、".join(parts))
    quote_text = data.get("quote_text")
    if isinstance(quote_text, str) and quote_text.strip():
        quote_body = quote_text.strip()
        quote_lines = [row for row in quote_body.splitlines() if row.strip()]
        if not (summary and quote_lines and all(row.strip() in summary for row in quote_lines)):
            lines.append("备货报价：\n" + quote_body)
    recommended = data.get("recommended")
    closest = data.get("closest")
    if recommended or closest:
        lines.append(f"推荐方案：{recommended or '无（都缺料）'}；缺口最少：{closest or '无'}")
    note = data.get("note")
    if isinstance(note, str) and note.strip():
        lines.append(f"说明：{note.strip()}")
    if reason in ("missing_materials", "option_not_applicable", "invalid_option"):
        lines.append("可按报价告知用户备料，或用 option 换方案后重新提交；dry_run=true 只勘察不施工。")
    if data.get("dry_run") is not True and any(k in data for k in ("cut", "filled", "drained")):
        parts = []
        for key, label in (("cut", "挖"), ("filled", "填"), ("drained", "排水")):
            if data.get(key) is not None:
                parts.append(f"{label} {data.get(key)}")
        if data.get("option"):
            parts.append(f"方案 {data.get('option')}")
        if data.get("wet_sponge"):
            parts.append(f"湿海绵 {data.get('wet_sponge')}")
        if parts:
            lines.append("结果：" + "，".join(parts))
    text = "\n".join(lines)
    if len(text) > TASK_RESULT_MAX_CHARS:
        text = text[: TASK_RESULT_MAX_CHARS - 1] + "…"
    return text


class CharacterSkills:
    """Thin skill facade over ``player_client`` + ``TaskManager``.

    ``notify`` (optional) receives completion/failure texts for background
    tasks.  ``audit`` (optional) receives ``character.*`` audit records.
    """

    def __init__(
        self,
        client: Any,
        tasks: TaskManager,
        *,
        config: Any,
        notify: Callable[[str], Any] | None = None,
        audit: Any | None = None,
        sleep: Callable[[float], Awaitable[Any]] | None = None,
        monotonic: Callable[[], float] | None = None,
        link: Any | None = None,
        goals: Any | None = None,
    ):
        self.client = client
        self.tasks = tasks
        self.config = config
        self.notify = notify
        self.audit = audit
        # 持久目标与计划（可选）：提交任务时接上当前步骤，结果回写时推进/停下目标。
        self.goals = goals
        self._sleep = sleep or asyncio.sleep
        self._monotonic = monotonic or time.monotonic
        # 提交任务后等待结果的上限（秒）：做完/停下就当场返回，没做完先返回当前进度。
        self.task_wait_seconds = 20.0
        self.task_wait_poll_interval = 0.25
        # 上一次已记审计的进度（run_id -> 进度 JSON），只在进度变化时记一行，避免轮询刷屏。
        self._audited_progress: dict[str, str] = {}
        # 插件 <-> 模组链路（可选）：用于 place.list / place.set / place.remove。
        # 未注入或未连接时地点管理只读静态配置，并明确告知动态地点不可见。
        self.link = link
        # 防止自动推进递归重入（自动提交下一步时不再触发新一轮自动推进）。
        self._advancing_goals: set[str] = set()

    # ------------------------------------------------------------------ helpers
    def _audit(self, record: dict[str, Any]) -> None:
        if self.audit is None:
            return
        try:
            self.audit.write(record)
        except Exception:  # noqa: BLE001
            pass

    def _sync_goal_for_task(
        self, task_id: str, *, result_data: Any = None, result_reason: str = ""
    ) -> Any | None:
        """把根任务状态回写到绑定的目标步骤（读不到目标记录时静默跳过）。"""

        if self.goals is None:
            return None
        try:
            task = self.tasks.get(task_id)
            if task is not None:
                return self.goals.sync_task_result(
                    task, result_data=result_data, result_reason=result_reason,
                )
        except Exception:  # noqa: BLE001
            return None
        return None

    def _suppress_task_notify(self, task_id: str, goal_id: Any = "") -> bool:
        """中间步骤或自动补做重试时抑制对发起处的通知（仍保留任务状态可查）。"""

        try:
            task = self.tasks.get(task_id)
            if task is None or int(task.get("notified") or 0):
                return False
            status = str(task.get("status") or "")
            run_status = str(task.get("run_status") or "")
            if not (
                status in ("completed", "failed")
                or (status == "paused" and run_status == "blocked")
            ):
                return False
            if not self.tasks.mark_notified(task_id):
                return False
        except Exception:  # noqa: BLE001
            return False
        self._audit({
            "kind": "task.notify.suppressed",
            "task_id": task_id,
            "goal_id": goal_id,
            "reason": "goal_continues",
        })
        return True

    async def _after_goal_sync(self, task_id: str, result: Any) -> None:
        """目标推进/补做后的收尾：抑制中间通知，并自动提交当前等待步骤。"""

        goal = getattr(result, "goal", None)
        if not isinstance(goal, dict):
            return
        if str(goal.get("status") or "") != "active":
            return
        steps = goal.get("steps") if isinstance(goal.get("steps"), list) else []
        try:
            index = int(goal.get("current_step") or 0)
        except (TypeError, ValueError):
            index = 0
        current = steps[index] if 0 <= index < len(steps) else None
        if not isinstance(current, dict):
            return
        if str(current.get("status") or "") != "pending" or str(current.get("task_id") or ""):
            return
        self._suppress_task_notify(task_id, goal.get("goal_id"))
        if goal.get("auto_advance"):
            await self._launch_goal_step(goal)

    async def _launch_goal_step(self, goal: Any) -> str:
        """自动提交目标当前等待且未绑定的步骤；同一来源已有任务时不重复提交。"""

        if not isinstance(goal, dict) or self.goals is None:
            return ""
        gid = str(goal.get("goal_id") or "")
        if not gid or gid in self._advancing_goals:
            return ""
        fresh = goal
        try:
            loaded = self.goals.get(gid)
            if isinstance(loaded, dict):
                fresh = loaded
        except Exception:  # noqa: BLE001
            pass
        if str(fresh.get("status") or "") != "active" or not fresh.get("auto_advance"):
            return ""
        steps = fresh.get("steps") if isinstance(fresh.get("steps"), list) else []
        try:
            index = int(fresh.get("current_step") or 0)
        except (TypeError, ValueError):
            index = 0
        step = steps[index] if 0 <= index < len(steps) else None
        if not isinstance(step, dict):
            return ""
        if str(step.get("status") or "") != "pending" or str(step.get("task_id") or ""):
            return ""
        source = str(fresh.get("source") or "user")
        try:
            if self.tasks.active_task(source) is not None:
                return ""
        except Exception:  # noqa: BLE001
            pass
        self._advancing_goals.add(gid)
        try:
            priority = int(fresh.get("priority") or 0)
            out = await self.submit_task(
                str(step.get("task") or ""),
                step.get("params") if isinstance(step.get("params"), dict) else {},
                requester=str(fresh.get("requester") or "unknown"),
                origin_kind=str(fresh.get("origin_kind") or ""),
                origin_ref=str(fresh.get("origin_ref") or ""),
                source=source,
                priority=priority or None,
                wait=False,
            )
        finally:
            self._advancing_goals.discard(gid)
        ok = "没做成" not in out and "我现在不在线" not in out and "我现在死了" not in out
        self._audit({
            "kind": "goal.step.auto_submitted",
            "goal_id": gid,
            "task": step.get("task"),
            "step_index": index,
            "ok": ok,
        })
        return out if ok else ""

    async def _advance_goal(self, goal_id: str | None = None) -> str:
        if self.goals is None:
            return ""
        goal: dict[str, Any] | None = None
        try:
            if goal_id:
                goal = self.goals.get(goal_id)
            else:
                goal = self.goals.active_goal("user") or self.goals.active_goal("autonomous")
        except Exception:  # noqa: BLE001
            return ""
        return await self._launch_goal_step(goal)

    async def _advance_active_goals(self) -> None:
        """轮询时补推进：离线/断线期间没提交成功的当前步骤，恢复后自动继续。"""

        if self.goals is None:
            return
        for source in ("user", "autonomous"):
            try:
                goal = self.goals.active_goal(source)
            except Exception:  # noqa: BLE001
                continue
            if isinstance(goal, dict) and goal.get("status") == "active" and goal.get("auto_advance"):
                await self._launch_goal_step(goal)

    def _stop_goal_for_task(self, task_id: str, reason: str = "") -> None:
        if self.goals is None:
            return
        try:
            self.goals.stop_for_task(task_id, reason)
        except Exception:  # noqa: BLE001
            pass

    def _goal_text_for_task(self, task_id: str) -> str:
        if self.goals is None:
            return ""
        try:
            goal = self.goals.goal_for_task(task_id)
        except Exception:  # noqa: BLE001
            return ""
        if not isinstance(goal, dict):
            return ""
        parts = [f"目标：{goal.get('description')}（{status_label(goal.get('status'))}）"]
        steps = goal.get("steps") if isinstance(goal.get("steps"), list) else []
        if steps:
            try:
                index = int(goal.get("current_step") or 0)
            except (TypeError, ValueError):
                index = 0
            if 0 <= index < len(steps) and isinstance(steps[index], dict):
                step = steps[index]
                title = step.get("title") or task_label(step.get("task"))
                line = f"计划：第 {index + 1}/{len(steps)} 步 {title}（{status_label(step.get('status'))}）"
                following = None
                for item in steps[index + 1:]:
                    if isinstance(item, dict) and str(item.get("status") or "") == "pending":
                        following = item
                        break
                if following is not None:
                    line += f"；下一步：{following.get('title') or task_label(following.get('task'))}"
                attempts = int(step.get("attempts") or 0)
                if attempts > 0:
                    line += f"；尝试 {attempts} 次"
                repairs = goal.get("repairs") if isinstance(goal.get("repairs"), list) else []
                if repairs and isinstance(repairs[-1], dict):
                    last = repairs[-1]
                    note = str(last.get("note") or last.get("action") or "").strip()
                    if note:
                        line += f"；最近补做：{note}"
                parts.append(line)
            else:
                parts.append(f"计划：共 {len(steps)} 步")
        if str(goal.get("status") or "") == "paused" and str(goal.get("reason") or "").strip():
            parts.append(f"卡点：{goal.get('reason')}")
        return "；".join(parts)

    async def _read_status(self) -> dict[str, Any] | None:
        try:
            status = await self.client.status()
        except PlayerClientError:
            return None
        return status if isinstance(status, dict) else None

    def _resolve_unknown(self, task_id: str, target: tuple[float, float, float], range_radius: int, reason: str) -> str:
        """After an ambiguous write: mark unknown, then verify by a read-only status check."""

        marked = self.tasks.mark_unknown(task_id, reason)
        if not marked.ok:
            return f"没做成：结果没能记下来（{marked.message}）。"
        return f"结果不确定（{reason}）。没有重发，我先核对一下有没有到达 {target}。"

    async def _verify_unknown(
        self, task_id: str, target: tuple[float, float, float], range_radius: int
    ) -> str:
        status = await self._read_status()
        pos = self_position(status) if status else None
        if pos is None:
            return "结果不确定，而且暂时读不到自己的位置；不能确认是否完成，没有重发。"
        reached = distance(pos, target) <= float(range_radius) + 1.0
        resolved = self.tasks.resolve_unknown(task_id, verified="already_done" if reached else "not_done")
        if not resolved.ok:
            return f"结果不确定，核对结果也没记下来（{resolved.message}）。"
        if reached:
            return "我核对过了：已经到目标附近了。"
        return "我核对过了：还没到目标，先停在这里等确认（不会自动重发）。"

    # ------------------------------------------------------------------ skills
    async def status(self) -> str:
        try:
            data = await self.client.status()
        except PlayerClientTimeout:
            return "角色状态查询超时，当前状态未知"
        except PlayerClientError as exc:
            return f"角色状态不可用：{exc}"
        return format_status(data)

    # ------------------------------------------------------------------ offline / wake (主动下线 + 叫醒)
    async def probe_status(self, timeout: float = 1.0) -> dict[str, Any] | None:
        """只读查询角色后端状态（叫醒判定用），带短超时；不可用时返回 None。"""

        try:
            status = await asyncio.wait_for(self._read_status(), timeout=max(0.05, float(timeout)))
        except (asyncio.TimeoutError, TimeoutError):
            return None
        return status if isinstance(status, dict) else None

    async def body_state_text(self) -> str:
        """当前角色状态摘要（每轮注入给模型；不含任务号、内部任务名和英文枚举）。"""

        try:
            status = await self.probe_status(timeout=0.8)
        except Exception:  # noqa: BLE001
            return ""
        if not isinstance(status, dict):
            return ""
        state = connection_state(status)
        if state != "connected":
            return f"- 你的角色现在：{STATE_LABELS.get(state, state)}。"
        me = status.get("self") if isinstance(status.get("self"), dict) else {}
        bits: list[str] = []
        pos = self_position(status)
        if pos:
            bits.append(f"位置 ({pos[0]:.1f}, {pos[1]:.1f}, {pos[2]:.1f})")
        stats: list[str] = []
        if me.get("health") is not None:
            stats.append(f"生命 {me.get('health')}")
        if me.get("food") is not None:
            stats.append(f"饥饿 {me.get('food')}")
        if stats:
            bits.append("，".join(stats))
        if status.get("dead") is True:
            bits.append("已经死亡、还没复活")
        else:
            held = me.get("held") if isinstance(me.get("held"), dict) else None
            if held and held.get("name"):
                bits.append(f"主手拿着 {held.get('name')}")
            else:
                bits.append("空手")
        lines = ["- 你的角色现在：" + "；".join(bits) + "。"]
        task_line = await self._active_task_line()
        if task_line:
            lines.append(task_line)
        return "\n".join(lines)

    async def _active_task_line(self) -> str:
        try:
            task = self.tasks.active_task("user") or self.tasks.active_task("autonomous")
        except Exception:  # noqa: BLE001
            task = None
        if task is None:
            try:
                rows = self.tasks.list_tasks()
            except Exception:  # noqa: BLE001
                rows = []
            latest = rows[-1] if rows else None
            if latest is not None and latest.get("status") == "paused":
                updated = latest.get("updated_at")
                if not isinstance(updated, (int, float)) or time.time() - float(updated) <= 1800:
                    label = task_label(latest.get("task_name") or latest.get("goal"))
                    detail = blocked_summary(None, latest.get("reason") or "blocked")
                    return f"- 上一件事：{label}（停下了：{detail}）。"
            return "- 你现在没在做事。"
        label = task_label(task.get("task_name") or task.get("goal"))
        status = str(task.get("status") or "")
        run_id = str(task.get("run_id") or "")
        run: dict[str, Any] | None = None
        client = self._task_client()
        if run_id and client is not None:
            try:
                data = await asyncio.wait_for(client.task_status(), timeout=0.8)
                runs = data.get("runs") if isinstance(data, dict) else None
                if isinstance(runs, list):
                    run = next((r for r in runs if isinstance(r, dict) and r.get("run_id") == run_id), None)
            except Exception:  # noqa: BLE001
                run = None
        run_state = str(run.get("state") or "") if isinstance(run, dict) else ""
        if run_state == "finished" and isinstance(run, dict):
            result = str(run.get("result_status") or "")
            reason = str(run.get("result_reason") or run.get("cancelled") or task.get("reason") or "")
            if result == "blocked":
                detail = blocked_summary(run.get("result_data"), reason or "blocked")
                return f"- 你正在做的事：{label}（停下了：{detail}）。"
            if result == "succeeded":
                return f"- 你正在做的事：{label}（刚做完）。"
            return f"- 你正在做的事：{label}（{status_label(result)}：{translate_reason(reason)}）。"
        if run_state == "suspended" or str(task.get("run_status") or "") == "suspended":
            return f"- 你正在做的事：{label}（被更高优先级的动作打断，稍后会自动接着做）。"
        if status == "paused":
            detail = blocked_summary(
                run.get("result_data") if isinstance(run, dict) else None,
                task.get("reason") or "blocked",
            )
            return f"- 你正在做的事：{label}（停下了：{detail}）。"
        progress = _progress_text(run.get("progress")) if isinstance(run, dict) else ""
        tail = f"，目前{progress}" if progress else ""
        return f"- 你正在做的事：{label}（{status_label(status)}）{tail}。"

    async def go_offline(self, reason: Any = "", *, requester: str = "") -> str:
        """主动下线休息：手动退出且不自动重连；有未完成任务或移动中时拒绝。"""

        quit_fn = getattr(self.client, "quit", None)
        if not callable(quit_fn):
            return "当前角色执行后端不支持主动下线"
        status = await self._read_status()
        if status is None:
            return "角色状态不可用（执行后端不可达或超时），未执行下线"
        state = connection_state(status)
        if state == "manual_exit":
            return "角色已经处于主动下线休息状态，无需重复下线"
        if state != "connected":
            return f"角色当前不是在线状态（{STATE_LABELS.get(state, state)}），未执行下线"
        active = self.tasks.active_task()
        if active is not None:
            self._audit({
                "kind": "character.offline.denied",
                "reason": "active_task",
                "task_id": active.get("task_id"),
                "task_status": active.get("status"),
            })
            return (
                f"拒绝下线：还有未完成任务 {active.get('task_id')}（状态 {active.get('status')}），"
                "先处理完或叫停后再下线"
            )
        if isinstance(status.get("motion"), dict):
            self._audit({"kind": "character.offline.denied", "reason": "moving"})
            return "拒绝下线：角色还在移动或跟随中，先叫停后再下线"
        cleaned = clean_chat(reason, 80) if reason else ""
        record: dict[str, Any] = {
            "kind": "character.offline", "requester": requester, "reason": cleaned, "ok": True,
        }
        try:
            await quit_fn()
        except PlayerClientTimeout:
            self._audit({"kind": "character.offline.unknown", "requester": requester, "reason": "timeout"})
            return "下线请求超时，角色是否已退出未知，请用角色状态核对后再决定，不要重复发送"
        except PlayerClientError as exc:
            self._audit({"kind": "character.offline.failed", "requester": requester, "reason": str(exc)})
            return f"下线失败：{exc}"
        after = await self._read_status()
        after_state = connection_state(after) if after is not None else "unknown"
        if after is not None and after_state == "manual_exit":
            record["last_exit_at"] = after.get("last_exit_at")
            record["last_exit_reason"] = after.get("last_exit_reason")
            self._audit(record)
            return "已主动下线休息（手动退出，不会自动重连；在 QQ 呼叫会由程序叫醒上线）"
        self._audit({"kind": "character.offline.unknown", "requester": requester, "observed_state": after_state})
        return (
            f"已发送下线请求，但回查状态为{STATE_LABELS.get(after_state, after_state)}，"
            "未能确认已退出，请用角色状态核对"
        )

    async def come_online(
        self, *, requester: str = "", wait_seconds: float | None = None
    ) -> dict[str, Any]:
        """把手动退出的角色叫醒上线：只用确定性程序，最多轮询 15 秒确认 connected。"""

        login_fn = getattr(self.client, "login", None)
        if not callable(login_fn):
            return {"ok": False, "already_online": False, "state": "unsupported",
                    "message": "当前角色执行后端不支持叫醒上线"}
        status = await self._read_status()
        if status is None:
            return {"ok": False, "already_online": False, "state": "unknown",
                    "message": "角色状态不可用（执行后端不可达或超时），未尝试叫醒上线"}
        state = connection_state(status)
        if state in ("connected", "connecting"):
            return {"ok": True, "already_online": True, "state": state,
                    "message": "角色已经在线" if state == "connected" else "角色正在连接中"}
        if state != "manual_exit":
            return {"ok": False, "already_online": False, "state": state,
                    "message": f"角色当前为{STATE_LABELS.get(state, state)}，不是主动下线状态，未重复叫醒上线"}
        limit = WAKE_CONNECT_TIMEOUT_SECONDS if wait_seconds is None else max(0.0, float(wait_seconds))
        self._audit({"kind": "character.wake.started", "requester": requester})
        try:
            await login_fn()
        except PlayerClientTimeout:
            self._audit({"kind": "character.wake", "requester": requester, "ok": False, "reason": "timeout"})
            return {"ok": False, "already_online": False, "state": "connecting",
                    "message": "叫醒上线请求超时，是否已开始连接未知"}
        except PlayerClientError as exc:
            self._audit({"kind": "character.wake", "requester": requester, "ok": False, "reason": str(exc)})
            return {"ok": False, "already_online": False, "state": state,
                    "message": f"叫醒上线失败：{exc}"}
        began = self._monotonic()
        last_state = "connecting"
        while True:
            cur = await self._read_status()
            if cur is not None:
                last_state = connection_state(cur)
                if last_state == "connected":
                    self._audit({"kind": "character.wake", "requester": requester, "ok": True})
                    return {"ok": True, "already_online": False, "state": "connected",
                            "message": "已重新上线并连接成功"}
            elapsed = self._monotonic() - began
            if elapsed >= limit:
                break
            await self._sleep(min(0.5, max(0.0, limit - elapsed)))
        self._audit({"kind": "character.wake", "requester": requester, "ok": False,
                     "reason": "connect_timeout", "state": last_state})
        return {"ok": False, "already_online": False, "state": last_state,
                "message": f"已请求上线，但 {limit:g} 秒内未确认连接"
                           f"（当前{STATE_LABELS.get(last_state, last_state)}）"}

    async def say(self, text: Any) -> str:
        cleaned = clean_chat(text, int(getattr(getattr(self.config, "limits", None), "chat_max_length", 256)))
        if not cleaned:
            return "拒绝：发言内容为空"
        try:
            result = await self.client.chat(cleaned)
        except PlayerClientTimeout:
            return "发言请求超时，是否已发出未知"
        except PlayerClientError as exc:
            return f"发言失败：{exc}"
        accepted = bool(result.get("accepted", True)) if isinstance(result, dict) else False
        self._audit({"kind": "character.say", "length": len(cleaned), "accepted": accepted})
        return "已在游戏内发言" if accepted else "服务端未接受发言"

    async def go(
        self,
        x: float,
        y: float,
        z: float,
        *,
        requester: str = "",
        range_radius: int = 1,
        task_id: str | None = None,
        timeout_ms: int | None = None,
        sneak: bool = False,
    ) -> str:
        try:
            tx, ty, tz = float(x), float(y), float(z)
        except (TypeError, ValueError):
            return "拒绝：坐标无效"
        radius = max(1, int(range_radius or 1))
        tid = str(task_id or f"char-go-{uuid.uuid4().hex[:8]}").strip()
        goal = f"move_to({tx:g},{ty:g},{tz:g},range={radius}{',sneak' if sneak else ''})"
        existing = self.tasks.get(tid)
        if existing is not None:
            if existing["goal"] != goal:
                return "拒绝：同号不同目标"
            if existing["status"] != "pending":
                return f"任务 {tid} 已存在（状态 {existing['status']}），不重复执行"
        else:
            status = await self._read_status()
            if status is None or connection_state(status) != "connected":
                return "角色当前不在线，未创建任务"
            if status.get("dead") is True:
                return "角色已死亡、尚未复活完成；复活并核对位置与背包前不接受新任务"
            pos = self_position(status)
            pc = self.config.player_client
            max_distance = float(getattr(pc, "max_move_distance", 256.0))
            if pos is not None and distance(pos, (tx, ty, tz)) > max_distance:
                return f"拒绝：目标距离超过上限 {max_distance:g} 格"
            submitted = self.tasks.submit(
                task_id=tid,
                source="user",
                requester=requester or "unknown",
                goal=goal,
                action_scope="move",
                quantity=1,
            )
            if not submitted.ok:
                return f"拒绝：{submitted.message}"
        started = self.tasks.start(tid, skill_version=SKILL_VERSIONS["move"])
        if not started.ok:
            return f"拒绝：{started.message}"
        # Write intent is recorded before the write call (SPEC §2.2).
        self.tasks.mark_step(tid, "intent:move", intent_emitted=True)

        pc = self.config.player_client
        wait_ms = int(timeout_ms) if timeout_ms is not None else int(
            float(getattr(pc, "nav_timeout_seconds", 65.0)) * 1000
        )
        self._audit({"kind": "character.move.started", "task_id": tid, "target": [tx, ty, tz], "range": radius, "sneak": bool(sneak)})
        try:
            result = await self.client.move(
                tx, ty, tz, range_radius=radius, timeout_ms=wait_ms, request_id=tid, sneak=bool(sneak)
            )
        except PlayerClientTimeout:
            self._audit({"kind": "character.move.unknown", "task_id": tid, "reason": "timeout"})
            return await self._timeout_result(tid, (tx, ty, tz), radius)
        except PlayerClientUnavailable as exc:
            self._audit({"kind": "character.move.unknown", "task_id": tid, "reason": "unavailable"})
            return self._resolve_unknown(tid, (tx, ty, tz), radius, f"执行后端不可达：{exc}")
        except PlayerClientError as exc:
            self.tasks.fail(tid, str(exc))
            self._audit({"kind": "character.move.failed", "task_id": tid, "reason": str(exc)})
            return f"移动失败：{exc}"

        outcome = str(result.get("result") or "") if isinstance(result, dict) else ""
        elapsed = result.get("elapsed_ms") if isinstance(result, dict) else None
        if outcome == "arrived":
            self.tasks.complete(tid, completed=1, remaining=0)
            self._audit({"kind": "character.move.completed", "task_id": tid, "elapsed_ms": elapsed})
            return f"已到达目标附近（任务 {tid}{f'，耗时 {elapsed} ms' if elapsed is not None else ''}）"
        if outcome == "stopped":
            task = self.tasks.get(tid)
            if task is not None and task["status"] in ACTIVE_STATUSES:
                self.tasks.stop(tid)
            self._audit({"kind": "character.move.stopped", "task_id": tid})
            return f"移动已被叫停（任务 {tid}）"
        if outcome in {"timeout", "disconnected"}:
            self._audit({"kind": "character.move.unknown", "task_id": tid, "reason": outcome})
            return self._resolve_unknown(tid, (tx, ty, tz), radius, f"后端返回 {outcome}")
        if outcome == "no_path":
            self.tasks.fail(tid, "no_path：没有可行路径（可能被完全封闭或无法到达）")
            self._audit({"kind": "character.move.failed", "task_id": tid, "reason": "no_path"})
            return f"无法到达目标：没有可行路径（目标可能被完全封闭或不可到达），任务 {tid} 已停止"
        if outcome == "stuck":
            replans = result.get("replans") if isinstance(result, dict) else None
            self.tasks.pause(tid, f"卡住：已改路重试 {replans if replans is not None else '?'} 次仍无位移")
            self._audit({"kind": "character.move.stuck", "task_id": tid, "replans": replans})
            return (
                f"角色卡住了：原地无位移，已尝试改路重试 {replans if replans is not None else '?'} 次仍不通，"
                f"任务 {tid} 已暂停并停止移动（需重新委托）"
            )
        if outcome == "died":
            self.tasks.fail(tid, "角色死亡，任务已停止")
            self._audit({"kind": "character.move.died", "task_id": tid})
            return f"角色死亡，任务 {tid} 已停止。已记录死亡位置；复活后需重新核对位置与背包才能接受新任务。"
        self.tasks.fail(tid, f"未知结果 {outcome or 'empty'}")
        return f"移动失败：后端返回未知结果 {outcome or '（空）'}"

    async def _timeout_result(self, task_id: str, target: tuple[float, float, float], radius: int) -> str:
        text = self._resolve_unknown(task_id, target, radius, "后端响应超时")
        # 超时后只做只读核对，绝不重发动作（SPEC §2.1「结果未知」）。
        verify = await self._verify_unknown(task_id, target, radius)
        return f"{text}\n{verify}"

    # ------------------------------------------------------------------ inventory / equip / toss / eat / interact
    async def inventory(self) -> str:
        try:
            data = await self.client.inventory()
        except PlayerClientTimeout:
            return "背包查询超时，当前背包未知"
        except PlayerClientError as exc:
            return f"背包读取失败：{exc}"
        return format_inventory(data)

    async def sort_inventory(self) -> str:
        """整理背包：合并同物品散叠（40+30 → 64+6），机械点击序列由 sidecar 脚本完成。"""
        try:
            result = await self.client.sort_inventory()
        except PlayerClientTimeout:
            return "背包整理超时，请先查看背包核对结果"
        except PlayerClientError as exc:
            return f"背包整理失败：{exc}"
        info = result.get("sorted") if isinstance(result, dict) else None
        inv = result.get("inventory") if isinstance(result, dict) else None
        merges = int(info.get("merges") or 0) if isinstance(info, dict) else 0
        total = inv.get("total_count") if isinstance(inv, dict) else None
        self._audit({"kind": "character.sort_inventory", "merges": merges, "total": total})
        if merges == 0:
            return "背包已整理：没有可合并的同物品散叠，未移动物品"
        items = inv.get("items") if isinstance(inv, dict) and isinstance(inv.get("items"), list) else []
        parts = []
        for it in items:
            if isinstance(it, dict):
                parts.append(f"{it.get('name')} ×{it.get('count')}")
        detail = f"；当前物品：{'、'.join(parts)}" if parts else ""
        return f"背包已整理：合并 {merges} 次，共 {total} 件{detail}"

    async def equip(self, item: Any, destination: str = "hand") -> str:
        name = str(item or "").strip()
        dest = str(destination or "hand").strip().lower()
        if not name:
            return "拒绝：未指定物品名"
        if dest not in EQUIP_DESTINATIONS:
            return f"拒绝：未知装备位置 {dest}（可选：{'/'.join(EQUIP_DESTINATIONS)}）"
        try:
            result = await self.client.equip(name, dest)
        except PlayerClientError as exc:
            return f"装备失败：{exc}"
        self._audit({"kind": "character.equip", "item": name, "destination": dest})
        place = "主手" if dest == "hand" else dest
        return f"已把 {name} 装备到{place}"

    async def toss(self, item: Any, count: int = 1) -> str:
        name = str(item or "").strip()
        if not name:
            return "拒绝：未指定物品名"
        try:
            n = int(count)
        except (TypeError, ValueError):
            return "拒绝：丢弃数量必须是正整数"
        if n < 1:
            return "拒绝：丢弃数量必须是正整数"
        try:
            result = await self.client.toss(name, n)
        except PlayerClientError as exc:
            return f"丢弃失败：{exc}"
        remaining = None
        inv = result.get("inventory") if isinstance(result, dict) else None
        if isinstance(inv, dict) and isinstance(inv.get("items"), list):
            remaining = sum(
                int(i.get("count") or 0) for i in inv["items"] if isinstance(i, dict) and i.get("name") == name
            )
        self._audit({"kind": "character.toss", "item": name, "count": n, "remaining": remaining})
        tail = f"（背包剩余 {remaining}）" if remaining is not None else ""
        return f"已丢弃 {name} ×{n}{tail}，请以背包与地面核对为准"

    async def eat(self, item: Any = None) -> str:
        name = str(item).strip() if item else None
        try:
            result = await self.client.eat(name)
        except PlayerClientError as exc:
            return f"进食失败：{exc}"
        ate = result.get("ate") if isinstance(result, dict) else None
        eaten = ate.get("name") if isinstance(ate, dict) else (name or "食物")
        before = result.get("food_before") if isinstance(result, dict) else None
        after = result.get("food_after") if isinstance(result, dict) else None
        self._audit({"kind": "character.eat", "item": eaten, "before": before, "after": after})
        if before is not None and after is not None:
            return f"已吃下 {eaten}（饥饿 {before} → {after}）"
        return f"已吃下 {eaten}"

    async def interact(self, x: float, y: float, z: float) -> str:
        try:
            bx, by, bz = int(float(x)), int(float(y)), int(float(z))
        except (TypeError, ValueError):
            return "拒绝：坐标无效"
        key = f"{bx},{by},{bz}"
        allowed = tuple(getattr(getattr(self.config, "player_client", None), "interact_targets", ()) or ())
        if key not in allowed:
            self._audit({"kind": "character.interact.denied", "target": key})
            return f"拒绝：位置 ({key}) 不在授权交互白名单内，未操作任何方块"
        try:
            result = await self.client.interact(bx, by, bz)
        except PlayerClientError as exc:
            return f"交互失败：{exc}"
        block = result.get("interacted") if isinstance(result, dict) else None
        block_name = block.get("name") if isinstance(block, dict) else "方块"
        self._audit({"kind": "character.interact", "target": key, "block": block_name})
        return f"已操作 {block_name}（位置 {key}）"

    async def shield(self, hold_ms: int = 1200, offhand: bool = False) -> str:
        """G07 举盾格挡：手持盾牌举起 hold_ms 毫秒（至少 1 秒）后释放。"""
        try:
            hold = int(hold_ms)
        except (TypeError, ValueError):
            return "拒绝：格挡时长必须是整数毫秒"
        hold = max(1000, min(30000, hold))
        try:
            result = await self.client.shield(hold, offhand=bool(offhand))
        except PlayerClientError as exc:
            return f"举盾失败：{exc}"
        observed = result.get("observed_ms") if isinstance(result, dict) else None
        self._audit({"kind": "character.shield", "hold_ms": hold, "observed_ms": observed})
        if observed is not None and int(observed) < 1000:
            return f"举盾了 {observed} 毫秒，未达到 1 秒格挡，请核对主手是否为盾牌"
        return f"已举盾格挡约 {hold} 毫秒并放下"

    # ------------------------------------------------------------------ follow / flee
    async def follow(
        self,
        player: Any,
        *,
        requester: str = "",
        task_id: str | None = None,
        timeout_seconds: float | None = None,
    ) -> str:
        """Follow an online player until caught up (stable within follow_distance) or timeout (G06)."""

        name = str(player or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_]{1,16}", name):
            return "拒绝：玩家名无效"
        pc = self.config.player_client
        distance_limit = float(getattr(pc, "follow_distance", 3.0))
        interval = float(getattr(pc, "follow_interval_seconds", 2.0))
        total = float(timeout_seconds) if timeout_seconds is not None else float(
            getattr(pc, "follow_timeout_seconds", 120.0)
        )
        tid = str(task_id or f"char-follow-{uuid.uuid4().hex[:8]}").strip()
        goal = f"follow({name},distance={distance_limit:g})"
        existing = self.tasks.get(tid)
        if existing is not None:
            if existing["goal"] != goal:
                return "拒绝：同号不同目标"
            if existing["status"] != "pending":
                return f"任务 {tid} 已存在（状态 {existing['status']}），不重复执行"
        else:
            status = await self._read_status()
            if status is None or connection_state(status) != "connected":
                return "角色当前不在线，未创建任务"
            if status.get("dead") is True:
                return "角色已死亡、尚未复活完成；复活并核对位置与背包前不接受新任务"
            players = status.get("players")
            if isinstance(players, list) and name not in players:
                return f"玩家 {name} 当前不在线或不可见，未创建任务"
            submitted = self.tasks.submit(
                task_id=tid,
                source="user",
                requester=requester or "unknown",
                goal=goal,
                action_scope="follow",
                quantity=1,
            )
            if not submitted.ok:
                return f"拒绝：{submitted.message}"
        started = self.tasks.start(tid, skill_version=SKILL_VERSIONS["follow"])
        if not started.ok:
            return f"拒绝：{started.message}"
        self.tasks.mark_step(tid, "intent:follow")
        timeout_ms = int(total * 1000)
        try:
            await self.client.follow(name, range_radius=max(1, int(round(distance_limit))), timeout_ms=timeout_ms, request_id=tid)
        except PlayerClientError as exc:
            self.tasks.fail(tid, f"跟随启动失败：{exc}")
            return f"跟随失败：{exc}"

        began = self._monotonic()
        streak = 0
        last_distance: float | None = None
        while self._monotonic() - began < total:
            await self._sleep(interval)
            status = await self._read_status()
            if status is None or connection_state(status) != "connected":
                await self._safe_stop(tid)
                self.tasks.fail(tid, "跟随中角色断线")
                return f"跟随失败：角色断线（任务 {tid}）"
            motion = status.get("motion")
            if not isinstance(motion, dict) or motion.get("type") != "follow":
                last_follow = status.get("last_follow") or {}
                reason = last_follow.get("reason") if isinstance(last_follow, dict) else None
                self.tasks.fail(tid, f"跟随中断：{reason or '目标离开或已停止'}")
                return f"跟随中断（{reason or '目标离开或已停止'}），任务 {tid} 已停止"
            dist = motion.get("distance")
            if dist is None:
                streak = 0
                continue
            last_distance = float(dist)
            if last_distance <= distance_limit:
                streak += 1
                if streak >= 2:
                    await self._safe_stop(tid)
                    self.tasks.complete(tid, completed=1, remaining=0)
                    self._audit({"kind": "character.follow.completed", "task_id": tid, "distance": last_distance})
                    return f"已跟上 {name}（距离 {last_distance:g} 格，任务 {tid} 完成）"
            else:
                streak = 0
        await self._safe_stop(tid)
        self.tasks.fail(tid, f"跟随超时（{total:g} 秒）")
        tail = f"，最后距离 {last_distance:g} 格" if last_distance is not None else ""
        return f"跟随超时（{total:g} 秒{tail}），任务 {tid} 已停止"

    async def _safe_stop(self, request_id: str | None = None) -> None:
        try:
            await self.client.stop(request_id=request_id)
        except PlayerClientError:
            pass

    async def flee(self, timeout_ms: int | None = None) -> str:
        """Move away from the nearest hazard block if one is close (sidecar rule-based)."""

        try:
            result = await self.client.flee(timeout_ms=int(timeout_ms) if timeout_ms else 5000)
        except PlayerClientError as exc:
            return f"避险失败：{exc}"
        if not isinstance(result, dict) or not result.get("fled"):
            return "附近没有检测到需要躲避的危险方块，未移动"
        threat = result.get("threat") or {}
        self._audit({"kind": "character.flee", "threat": threat, "result": result.get("result")})
        outcome = result.get("result")
        if outcome == "arrived":
            return f"已避开危险（{threat}）并移动到安全位置"
        if outcome == "hazard":
            return "避险途中危险监测再次触发，已立即停下"
        return f"已向远离危险方向移动，但未到达目标位置（{outcome or '未知'}）"

    async def turn(self, x: float, y: float, z: float) -> str:
        """G06 转向：让角色真实转向并看向指定点；只改朝向，不移动。"""
        try:
            tx, ty, tz = float(x), float(y), float(z)
        except (TypeError, ValueError):
            return "拒绝：坐标无效"
        try:
            result = await self.client.turn(tx, ty, tz)
        except PlayerClientTimeout:
            return "转向超时，朝向未知，请用角色状态核对"
        except PlayerClientError as exc:
            return f"转向失败：{exc}"
        yaw = result.get("yaw_deg") if isinstance(result, dict) else None
        self._audit({"kind": "character.turn", "target": [tx, ty, tz], "yaw_deg": yaw})
        if yaw is not None:
            return f"已转向 ({tx:g},{ty:g},{tz:g})，当前朝向角 {yaw}°"
        return f"已转向 ({tx:g},{ty:g},{tz:g})"

    async def swim(
        self,
        x: float,
        y: float,
        z: float,
        *,
        range_radius: int = 1,
        task_id: str | None = None,
        timeout_ms: int | None = None,
    ) -> str:
        """G06 游泳：脚本确定性游到目标点附近（不挖、不放、不传送）。"""
        try:
            tx, ty, tz = float(x), float(y), float(z)
        except (TypeError, ValueError):
            return "拒绝：坐标无效"
        radius = max(1, int(range_radius or 1))
        tid = str(task_id or f"char-swim-{uuid.uuid4().hex[:8]}").strip()
        pc = self.config.player_client
        wait_ms = int(timeout_ms) if timeout_ms is not None else int(
            float(getattr(pc, "nav_timeout_seconds", 65.0)) * 1000
        )
        self._audit({"kind": "character.swim.started", "task_id": tid, "target": [tx, ty, tz], "range": radius})
        try:
            result = await self.client.swim(
                tx, ty, tz, range_radius=radius, timeout_ms=wait_ms, request_id=tid
            )
        except PlayerClientTimeout:
            self._audit({"kind": "character.swim.unknown", "task_id": tid, "reason": "timeout"})
            return "游泳超时，结果未知，请用角色状态核对位置后再决定是否重试"
        except PlayerClientError as exc:
            self._audit({"kind": "character.swim.failed", "task_id": tid, "reason": str(exc)})
            return f"游泳失败：{exc}"
        outcome = str(result.get("result") or "") if isinstance(result, dict) else ""
        if outcome == "arrived":
            self._audit({"kind": "character.swim.arrived", "task_id": tid})
            dist = result.get("distance") if isinstance(result, dict) else None
            if dist is not None:
                return f"已游到 ({tx:g},{ty:g},{tz:g}) 附近（距离 {dist} 格）"
            return f"已游到 ({tx:g},{ty:g},{tz:g}) 附近"
        if outcome == "stopped":
            return "游泳已停止"
        if outcome == "timeout":
            return "游泳超时，未能到达，请用角色状态核对位置"
        return f"游泳未到达：{outcome or '未知'}"

    # ------------------------------------------------------------------ places（登记地点）
    def _place_link(self) -> Any | None:
        link = getattr(self, "link", None)
        if link is None or not callable(getattr(link, "is_connected", None)) or not link.is_connected():
            return None
        return link

    def _place_timeout(self) -> float:
        link_cfg = getattr(self.config, "link", None)
        value = getattr(link_cfg, "request_timeout_seconds", 5.0) if link_cfg is not None else 5.0
        try:
            return max(1.0, float(value))
        except (TypeError, ValueError):
            return 5.0

    def _static_places(self) -> list[dict[str, Any]]:
        pc = getattr(self.config, "player_client", None)
        return [dict(p) for p in (getattr(pc, "places", []) or []) if isinstance(p, dict)]

    async def _dynamic_places(self) -> list[dict[str, Any]] | None:
        """读取模组侧动态地点；链路不可用或请求失败返回 None（区别于“空列表”）。"""
        link = self._place_link()
        if link is None:
            return None
        try:
            res = await link.request("place.list", {}, timeout=self._place_timeout())
        except Exception:  # noqa: BLE001
            return None
        items = res.get("places") if isinstance(res, dict) else None
        if not isinstance(items, list):
            return None
        return [dict(p) for p in items if isinstance(p, dict)]

    async def all_places(self) -> list[dict[str, Any]]:
        dynamic = await self._dynamic_places()
        return merge_places(dynamic or [], self._static_places())

    async def places_text(self) -> str:
        dynamic = await self._dynamic_places()
        merged = merge_places(dynamic or [], self._static_places())
        text = format_places_for_llm(merged)
        if dynamic is None:
            text += "\n（服务端链路未连接：动态登记的地点暂不可见；以上仅来自插件静态配置）"
        return text

    async def place_set(
        self,
        *,
        action: str,
        name: Any,
        x: float | None = None,
        y: float | None = None,
        z: float | None = None,
        player: str = "",
        range_value: int | None = None,
        stay_seconds: float | None = None,
        actor: str = "",
        privileged: bool = False,
        source: str = "llm",
    ) -> str:
        """新增（add）或修改（update）地点；权限由调用方按 privileged 标记传入。"""
        link = self._place_link()
        if link is None:
            return "未能登记地点：服务端链路未连接"
        place_name = str(name or "").strip()
        if not place_name:
            return "拒绝：缺少地点名 name"
        act = "add" if action == "add" else "update"
        has_coords = x is not None and y is not None and z is not None
        params: dict[str, Any] = {"name": place_name, "mode": act, "source": source, "actor": actor}
        if has_coords:
            params.update({"x": x, "y": y, "z": z})
        else:
            target = str(player or "").strip()
            if not target:
                status = await self._read_status()
                target = str(status.get("username") or "").strip() if isinstance(status, dict) else ""
                if not target:
                    return "未能登记地点：无法确定 mono 当前在线角色的位置（角色可能不在线），请提供坐标或待角色上线后再试"
            params["player"] = target
        if range_value is not None:
            params["range"] = range_value
        if stay_seconds is not None:
            params["stay_seconds"] = stay_seconds

        static_names = {str(p.get("name") or "") for p in self._static_places()}
        existing: dict[str, Any] | None = None
        if not privileged:
            dynamic = await self._dynamic_places()
            existing = next((p for p in (dynamic or []) if str(p.get("name") or "") == place_name), None)
            if act == "update":
                if existing is None:
                    if place_name in static_names:
                        return f"拒绝：地点「{place_name}」来自插件配置，只有管理员可以修改；普通成员只能新增地点"
                    return f"拒绝：未找到 LLM 自行登记的地点「{place_name}」；新增请用 action=add"
                if str(existing.get("source") or "") != "llm":
                    return f"拒绝：地点「{place_name}」不是 LLM 自行登记的，只有管理员/服主可以修改"

        try:
            result = await link.request("place.set", params, timeout=self._place_timeout())
        except LinkTimeout:
            return "登记地点超时，结果未知，请先用 mc_place list 核对是否已写入，不要直接重试"
        except LinkRemoteError as exc:
            reason = str((getattr(exc, "data", {}) or {}).get("reason") or "")
            if (act == "update" and privileged and place_name in static_names
                    and reason == "place_not_found"):
                # 管理员修改静态配置地点：写入同名动态地点覆盖（合并时动态优先）。
                params["mode"] = "upsert"
                try:
                    result = await link.request("place.set", params, timeout=self._place_timeout())
                except LinkTimeout:
                    return "登记地点超时，结果未知，请先用 mc_place list 核对是否已写入，不要直接重试"
                except LinkRemoteError as exc2:
                    return f"未能修改地点：{clean_chat(getattr(exc2, 'message', '') or str(exc2), 200)}"
            else:
                return f"未能{'新增' if act == 'add' else '修改'}地点：{clean_chat(getattr(exc, 'message', '') or str(exc), 200)}"
        except Exception as exc:  # noqa: BLE001
            return f"未能登记地点：{str(exc)[:120]}"
        place = result.get("place") if isinstance(result, dict) else None
        outcome = str(result.get("action") or "") if isinstance(result, dict) else ""
        self._audit({"kind": "character.place.set", "action": outcome or act,
                     "name": place_name, "actor": actor, "source": source})
        line = place_line(place) if isinstance(place, dict) else f"- {place_name}"
        verb = "已更新地点" if outcome == "updated" else "已登记地点"
        return f"{verb}{line[2:]}"

    async def place_remove(self, *, name: Any, actor: str = "", privileged: bool = False,
                           source: str = "llm") -> str:
        link = self._place_link()
        if link is None:
            return "未能删除地点：服务端链路未连接"
        place_name = str(name or "").strip()
        if not place_name:
            return "拒绝：缺少地点名 name"
        static_names = {str(p.get("name") or "") for p in self._static_places()}
        if not privileged:
            dynamic = await self._dynamic_places()
            existing = next((p for p in (dynamic or []) if str(p.get("name") or "") == place_name), None)
            if existing is None:
                if place_name in static_names:
                    return f"拒绝：地点「{place_name}」来自插件配置，只有管理员可以处理；普通成员只能删除 LLM 自行登记的地点"
                return f"未找到地点「{place_name}」"
            if str(existing.get("source") or "") != "llm":
                return f"拒绝：地点「{place_name}」不是 LLM 自行登记的，只有管理员/服主可以删除"
        try:
            await link.request(
                "place.remove", {"name": place_name, "source": source, "actor": actor},
                timeout=self._place_timeout(),
            )
        except LinkTimeout:
            return "删除地点超时，结果未知，请先用 mc_place list 核对后再决定"
        except LinkRemoteError as exc:
            reason = str((getattr(exc, "data", {}) or {}).get("reason") or "")
            if privileged and place_name in static_names and reason == "place_not_found":
                return (
                    f"「{place_name}」来自插件配置，动态登记里没有同名地点，无法在此删除；"
                    "请在插件配置 player_client.places 中移除（同名动态地点才能在此删除）"
                )
            return f"未能删除地点：{clean_chat(getattr(exc, 'message', '') or str(exc), 200)}"
        except Exception as exc:  # noqa: BLE001
            return f"未能删除地点：{str(exc)[:120]}"
        self._audit({"kind": "character.place.remove", "name": place_name, "actor": actor, "source": source})
        return f"已删除地点「{place_name}」"

    async def commission_to_place(
        self,
        place: Any,
        *,
        requester: str = "",
        task_id: str | None = None,
        timeout_ms: int | None = None,
    ) -> dict[str, Any]:
        """G12 综合委托：去已登记的公开地点，绕墙/开授权门/到达核对/停留，游戏内说一次。"""
        name = str(place or "").strip()
        places = await self.all_places()
        found = next((p for p in places if str(p.get("name")) == name), None)
        if found is None:
            available = "、".join(str(p.get("name")) for p in places) or "无"
            return {
                "ok": False, "arrived": False, "duplicate": False, "notify_qq": False,
                "message": f"未登记地点 {name or '(空)'}；已登记：{available}",
            }
        tx, ty, tz = float(found["x"]), float(found["y"]), float(found["z"])
        radius = max(1, int(found.get("range", 2)))
        stay = max(0.0, float(found.get("stay_seconds", 10.0)))
        doors = [list(d) for d in (found.get("open_doors") or [])]
        tid = str(task_id or f"char-commission-{uuid.uuid4().hex[:8]}").strip()
        goal = f"commission_place({name})"
        existing = self.tasks.get(tid)
        if existing is not None:
            if existing["goal"] != goal:
                return {"ok": False, "arrived": False, "duplicate": False, "notify_qq": False,
                        "message": "拒绝：同号不同目标"}
            if existing["status"] != "pending":
                return {"ok": True, "arrived": False, "duplicate": True, "notify_qq": False,
                        "message": f"任务 {tid} 已存在（状态 {existing['status']}），不重复执行、不重复汇报"}
        else:
            status = await self._read_status()
            if status is None or connection_state(status) != "connected":
                return {"ok": False, "arrived": False, "duplicate": False, "notify_qq": False,
                        "message": "角色当前不在线，未创建任务"}
            if status.get("dead") is True:
                return {"ok": False, "arrived": False, "duplicate": False, "notify_qq": False,
                        "message": "角色已死亡、尚未复活完成；复活并核对位置与背包前不接受新任务"}
            pos = self_position(status)
            pc = self.config.player_client
            max_distance = float(getattr(pc, "max_move_distance", 256.0))
            if pos is not None and distance(pos, (tx, ty, tz)) > max_distance:
                return {"ok": False, "arrived": False, "duplicate": False, "notify_qq": False,
                        "message": f"拒绝：目标距离超过上限 {max_distance:g} 格"}
            submitted = self.tasks.submit(
                task_id=tid,
                source="user",
                requester=requester or "unknown",
                goal=goal,
                action_scope="move",
                quantity=1,
            )
            if not submitted.ok:
                return {"ok": False, "arrived": False, "duplicate": False, "notify_qq": False,
                        "message": f"拒绝：{submitted.message}"}
        started = self.tasks.start(tid, skill_version=SKILL_VERSIONS["commission"])
        if not started.ok:
            return {"ok": False, "arrived": False, "duplicate": False, "notify_qq": False,
                    "message": f"拒绝：{started.message}"}
        self.tasks.mark_step(tid, "intent:commission")
        pc = self.config.player_client
        wait_ms = int(timeout_ms) if timeout_ms is not None else int(
            float(getattr(pc, "nav_timeout_seconds", 65.0)) * 1000
        )
        self._audit({"kind": "character.commission.started", "task_id": tid, "place": name,
                     "target": [tx, ty, tz], "open_doors": doors})
        anchor = pos if pos is not None else (tx - 1.0, ty, tz)
        try:
            for idx, d in enumerate(doors):
                dx, dy, dz = int(d[0]), int(d[1]), int(d[2])
                # 以门方块中心为基准算门前/门后落点，避免贴墙走被门框卡住。
                cx, cz = dx + 0.5, dz + 0.5
                vx, vz = tx - anchor[0], tz - anchor[2]
                length = math.hypot(vx, vz) or 1.0
                ux, uz = vx / length, vz / length
                appx, appz = cx - ux * 1.9, cz - uz * 1.9
                ex, ez = cx + ux * 1.9, cz + uz * 1.9
                approach = await self.client.move(
                    appx, float(dy), appz, range_radius=1, timeout_ms=wait_ms,
                    request_id=f"{tid}-a{idx}",
                )
                a_out = str(approach.get("result") or "") if isinstance(approach, dict) else ""
                if a_out != "arrived":
                    self.tasks.fail(tid, f"door_approach_{a_out or 'unknown'}")
                    return {"ok": False, "arrived": False, "duplicate": False, "notify_qq": False,
                            "message": f"前往{name}时没能走到授权门 ({dx},{dy},{dz}) 前（{a_out or '未知'}），未汇报到达"}
                through = await self.client.walk_through_door(
                    dx, dy, dz, ex, float(dy), ez, timeout_ms=4000, request_id=f"{tid}-d{idx}"
                )
                if not (isinstance(through, dict) and through.get("passed")):
                    why = str(through.get("result") or "unknown") if isinstance(through, dict) else "unknown"
                    self.tasks.fail(tid, f"door_{why}")
                    return {"ok": False, "arrived": False, "duplicate": False, "notify_qq": False,
                            "message": f"前往{name}时没能通过授权门 ({dx},{dy},{dz})：{why}，未汇报到达"}
                anchor = (ex, float(dy), ez)
            result = await self.client.move(
                tx, ty, tz, range_radius=radius, timeout_ms=wait_ms, request_id=tid,
            )
        except PlayerClientTimeout:
            self._audit({"kind": "character.commission.unknown", "task_id": tid, "reason": "timeout"})
            return {"ok": False, "arrived": False, "duplicate": False, "notify_qq": False,
                    "message": f"前往{name}途中超时，结果未知，请先用角色状态核对位置，未汇报到达"}
        except PlayerClientError as exc:
            self.tasks.fail(tid, str(exc))
            self._audit({"kind": "character.commission.failed", "task_id": tid, "reason": str(exc)})
            return {"ok": False, "arrived": False, "duplicate": False, "notify_qq": False,
                    "message": f"前往{name}失败：{exc}"}
        outcome = str(result.get("result") or "") if isinstance(result, dict) else ""
        if outcome != "arrived":
            self.tasks.fail(tid, f"move_{outcome or 'unknown'}")
            return {"ok": False, "arrived": False, "duplicate": False, "notify_qq": False,
                    "message": f"没能到达{name}（{outcome or '未知'}），未汇报到达"}
        began = self._monotonic()
        stayed = 0.0
        left = False
        while stay > 0 and self._monotonic() - began < stay:
            await self._sleep(0.5)
            cur = await self._read_status()
            pos = self_position(cur) if cur else None
            if pos is None or distance(pos, (tx, ty, tz)) > radius + 1.5:
                left = True
                break
            stayed = self._monotonic() - began
        if left:
            self.tasks.fail(tid, "left_place")
            return {"ok": False, "arrived": False, "duplicate": False, "notify_qq": False,
                    "message": f"到达{name}后未停留够 {stay:g} 秒就离开了，未汇报到达"}
        # 到达确认后才发言，且只在这里说一次。
        said = True
        try:
            await self.client.chat(f"我到{name}了，在这里等。", request_id=tid)
        except PlayerClientError:
            said = False
        self.tasks.complete(tid, completed=1, remaining=0)
        self._audit({"kind": "character.commission.arrived", "task_id": tid, "place": name,
                     "stayed_seconds": round(stayed, 2), "said": said})
        return {
            "ok": True, "arrived": True, "duplicate": False, "notify_qq": True,
            "place": name, "task_id": tid, "stayed_seconds": round(stayed, 2), "said": said,
            "qq_text": f"我到{name}了，已经在这里等。",
            "message": (
                f"已到达{name}并停留 {stayed:.0f} 秒，已在游戏公屏说了一次"
                if said else f"已到达{name}并停留 {stayed:.0f} 秒，但游戏公屏发言失败"
            ),
        }

    # ------------------------------------------------------------------ task runtime (T3)
    def _task_client(self) -> Any | None:
        client = self.client
        for name in ("task_catalog", "task_run", "task_status", "task_cancel"):
            if not callable(getattr(client, name, None)):
                return None
        return client

    async def task_catalog(self) -> str:
        client = self._task_client()
        if client is None:
            return "当前执行后端不支持任务目录（需要 mcagent-body）"
        try:
            data = await client.task_catalog()
        except PlayerClientError as exc:
            return f"任务目录不可用：{exc}"
        tasks = data.get("tasks") if isinstance(data, dict) else None
        if not isinstance(tasks, list) or not tasks:
            lines = ["暂无已注册任务（尚未实现、未启用或未通过冒烟）"]
        else:
            lines = ["已注册任务（只填任务名与语义参数，不填逐块坐标）："]
            for item in tasks[:20]:
                if not isinstance(item, dict) or not item.get("name"):
                    continue
                params = item.get("params") if isinstance(item.get("params"), dict) else {}
                ptext = "，".join(f"{k}:{self._param_hint(v)}" for k, v in params.items()) or "无"
                lines.append(f"- {item['name']}（{item.get('title') or '未命名'}）参数：{ptext}")
            if len(tasks) > 20:
                lines.append(f"…共 {len(tasks)} 个，请按名称选择")
        blueprints = data.get("blueprints") if isinstance(data, dict) else None
        if isinstance(blueprints, dict):
            parts: list[str] = []
            b_templates = [str(x) for x in blueprints.get("templates") or [] if isinstance(x, str)]
            b_villages = [str(x) for x in blueprints.get("villages") or [] if isinstance(x, str)]
            b_plans = [str(x) for x in blueprints.get("plans") or [] if isinstance(x, str)]
            if b_templates:
                parts.append("地标模板 template：" + "、".join(b_templates))
            if b_villages:
                parts.append("村庄小屋 village：" + "、".join(b_villages))
            if b_plans:
                parts.append("勘测计划 plan：" + "、".join(b_plans[:20]))
            if parts:
                lines.append(
                    "可建造蓝图（mc_do(action=build.design, params={region, kind:template|village|plan, ...})，"
                    "template/village/plan 按 kind 任选其一给名称，可选 scale/orientation/anchor）：" + "；".join(parts)
                )
        lines.append(templates_text())
        regions_line = self._regions_text()
        if regions_line:
            lines.append(regions_line)
        lines.append("参数带（可选）可省略；enum 只能取列出的值。用 mc_do(action=任务名, params={...}) 提交，结果与缺料报价用 mc_task(action=status) 查看。")
        return "\n".join(lines)

    def _regions_text(self) -> str:
        """按白名单/黑名单模式把已登记区域列给模型，供它自行选择或换算坐标。"""

        pc = getattr(self.config, "player_client", None)
        regions = list(getattr(pc, "regions", []) or [])
        whitelist = bool(getattr(pc, "regions_whitelist", True))
        parts = region_parts(regions)
        if whitelist:
            if not parts:
                return (
                    "当前没有登记任何授权区域（白名单模式）：不能按坐标指定任务范围，"
                    "只有不需要区域的任务可以提交；需要范围时请服主登记区域。"
                )
            return (
                "已登记授权区域（任务参数 region 可填区域名，也可填坐标 {min:[x,y,z], max:[x,y,z]}、"
                '{center:[x,y,z], radius} 或 "x1,y1,z1,x2,y2,z2"，坐标范围须完整落在授权区域内；'
                "place/anchor 可填地点名或坐标 {x,y,z,range}，坐标点须落在授权区域内；"
                "用户用自然语言说范围时，按上下文里的调用方/角色位置和用户所指自行选区域或坐标，"
                "不要让用户点任务名或区域 ID）：" + "、".join(parts)
            )
        if not parts:
            return (
                "当前没有登记禁区（黑名单模式）：任务参数 region 用坐标指定任意范围，"
                "place/anchor 可填地点名或坐标 {x,y,z,range}。"
            )
        return (
            "已登记禁区（黑名单模式：这些区域不能操作，region 不能用区域名，也不能用与禁区重叠的坐标；"
            "place/anchor 坐标点不得在禁区内；请用坐标指定禁区以外的范围）：" + "、".join(parts)
        )

    @staticmethod
    def _param_hint(kind: Any) -> str:
        """把侧车参数类型描述转成 LLM 好读的短提示（保留 region:region_id 这类原名）。"""

        text = str(kind or "").strip()
        optional = text.endswith("?")
        if optional:
            text = text[:-1]
        if text.startswith("enum:"):
            text = "可选 " + "/".join(part for part in text[5:].split("|") if part)
        elif text == "bool":
            text = "true/false"
        return f"{text}（可选）" if optional else text

    @staticmethod
    def _scope_summary(scope: dict[str, Any] | None) -> dict[str, Any] | None:
        if not isinstance(scope, dict) or not scope:
            return None
        summary: dict[str, Any] = {}
        regions = scope.get("regions")
        if isinstance(regions, list):
            summary["regions"] = [str(r.get("id")) for r in regions if isinstance(r, dict)]
        places = scope.get("places")
        if isinstance(places, list):
            summary["places"] = [str(p.get("id")) for p in places if isinstance(p, dict)]
        return summary or None

    def _resolve_task_scope(
        self,
        payload: dict[str, Any],
        place_list: list[dict[str, Any]] | None = None,
        task: str | None = None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """把语义参数中的 region/place（以及 build.structure/build.design 的 place 型 anchor）解析为只含被申请项的授权范围。

        region/place/anchor 既接受已登记名称，也接受坐标；坐标会生成自定义 scope 项，并把 payload 里的
        对应字段改写为该项 id，供侧车任务按 id 匹配。坐标是否允许由 player_client.regions_whitelist 决定。
        """
        pc = getattr(self.config, "player_client", None)
        scope: dict[str, Any] = {}
        regions = list(getattr(pc, "regions", []) or [])
        whitelist = bool(getattr(pc, "regions_whitelist", True))
        region_bounds: tuple[float, float, float, float, float, float] | None = None
        region_label = ""

        def _bounds(box: dict[str, Any]) -> tuple[float, float, float, float, float, float]:
            return (
                float(box["min"]["x"]), float(box["min"]["y"]), float(box["min"]["z"]),
                float(box["max"]["x"]), float(box["max"]["y"]), float(box["max"]["z"]),
            )

        def _contains(outer: tuple[float, ...], inner: tuple[float, ...]) -> bool:
            return (
                outer[0] <= inner[0] and outer[1] <= inner[1] and outer[2] <= inner[2]
                and outer[3] >= inner[3] and outer[4] >= inner[4] and outer[5] >= inner[5]
            )

        def _intersects(a: tuple[float, ...], b: tuple[float, ...]) -> bool:
            return (
                a[0] <= b[3] and a[3] >= b[0]
                and a[1] <= b[4] and a[4] >= b[1]
                and a[2] <= b[5] and a[5] >= b[2]
            )

        def _point_in_box(point: tuple[float, float, float], box: tuple[float, ...]) -> bool:
            return (
                box[0] <= point[0] <= box[3]
                and box[1] <= point[1] <= box[4]
                and box[2] <= point[2] <= box[5]
            )

        def _available_regions() -> str:
            return "、".join(str(r.get("name")) for r in regions if isinstance(r, dict) and r.get("name")) or "无"

        def _check_coord_region(box: dict[str, Any]) -> str | None:
            bounds = _bounds(box)
            if whitelist:
                if not any(_contains(_bounds(r), bounds) for r in regions if isinstance(r, dict)):
                    return (
                        f"拒绝：坐标区域 x {bounds[0]:g}..{bounds[3]:g}，y {bounds[1]:g}..{bounds[4]:g}，"
                        f"z {bounds[2]:g}..{bounds[5]:g} 不在任何已登记授权区域内"
                        f"（白名单模式；已登记区域：{_available_regions()}）"
                    )
                return None
            hits = [
                str(r.get("name"))
                for r in regions
                if isinstance(r, dict) and _intersects(_bounds(r), bounds)
            ]
            if hits:
                return f"拒绝：坐标区域与禁区 {'、'.join(hits)} 重叠（黑名单模式）"
            return None

        def _check_coord_point(point: tuple[float, float, float], label: str) -> str | None:
            if whitelist:
                if not any(_point_in_box(point, _bounds(r)) for r in regions if isinstance(r, dict)):
                    return (
                        f"拒绝：{label} 坐标 ({point[0]:g}, {point[1]:g}, {point[2]:g}) 不在任何已登记授权区域内"
                        f"（白名单模式；已登记区域：{_available_regions()}）"
                    )
                return None
            hits = [
                str(r.get("name"))
                for r in regions
                if isinstance(r, dict) and _point_in_box(point, _bounds(r))
            ]
            if hits:
                return (
                    f"拒绝：{label} 坐标 ({point[0]:g}, {point[1]:g}, {point[2]:g}) "
                    f"位于禁区 {'、'.join(hits)} 内（黑名单模式）"
                )
            return None

        if "region" in payload:
            region = payload.get("region")
            found = (
                next(
                    (r for r in regions if isinstance(r, dict) and str(r.get("name")) == region),
                    None,
                )
                if isinstance(region, str)
                else None
            )
            if found is not None:
                if not whitelist:
                    return None, (
                        f"拒绝：区域 {region} 在黑名单模式下是禁区，不能按名称选用；"
                        "请用坐标指定禁区以外的范围"
                    )
                box = {"id": str(found["name"]), "min": dict(found["min"]), "max": dict(found["max"])}
                scope["regions"] = [box]
                region_label = str(found["name"])
                try:
                    region_bounds = _bounds(box)
                except (KeyError, TypeError, ValueError):
                    region_bounds = None
            else:
                if isinstance(region, str) and region.strip() and not _COORD_SPLIT_RE.search(region.strip()):
                    return None, (
                        f"拒绝：未登记区域 {region}；已登记区域：{_available_regions()}；也可直接填坐标范围"
                    )
                box, err = _parse_region_coords(region)
                if err:
                    return None, f"拒绝：{err}"
                policy_err = _check_coord_region(box)
                if policy_err:
                    return None, policy_err
                taken = {str(r.get("name")) for r in regions if isinstance(r, dict)}
                index = 1
                rid = f"custom_region_{index}"
                while rid in taken:
                    index += 1
                    rid = f"custom_region_{index}"
                scope["regions"] = [{"id": rid, "min": box["min"], "max": box["max"]}]
                payload["region"] = rid
                region_label = rid
                region_bounds = _bounds(box)

        def _resolve_place(raw_place: Any, label: str) -> tuple[dict[str, Any] | None, str | None]:
            places = list(place_list) if place_list is not None else list(getattr(pc, "places", []) or [])
            if isinstance(raw_place, str):
                found = next(
                    (p for p in places if isinstance(p, dict) and str(p.get("name")) == raw_place),
                    None,
                )
                if found is not None:
                    return {
                        "id": str(found["name"]),
                        "x": found["x"],
                        "y": found["y"],
                        "z": found["z"],
                        "range": max(1, int(found.get("range", 2))),
                    }, None
                if not raw_place.strip() or not _COORD_SPLIT_RE.search(raw_place.strip()):
                    if not raw_place.strip():
                        if label == "anchor":
                            return None, "拒绝：anchor 必须是 center / corner 或登记地点 ID"
                        return None, f"拒绝：{label} 必须是登记地点 ID"
                    available = "、".join(str(p.get("name")) for p in places if isinstance(p, dict)) or "无"
                    return None, (
                        f"拒绝：未登记地点 {raw_place}；已登记地点：{available}；也可直接填坐标 {{x,y,z,range}}"
                    )
            elif not isinstance(raw_place, (dict, list, tuple)):
                if label == "anchor":
                    return None, "拒绝：anchor 必须是 center / corner 或登记地点 ID"
                return None, f"拒绝：{label} 必须是登记地点 ID"
            spec, err = _parse_place_coords(raw_place)
            if err:
                return None, f"拒绝：{err.replace('place', label, 1)}"
            policy_err = _check_coord_point((spec["x"], spec["y"], spec["z"]), label)
            if policy_err:
                return None, policy_err
            taken = {str(p.get("name")) for p in places if isinstance(p, dict)}
            taken.update(str(e.get("id")) for e in (scope.get("places") or []) if isinstance(e, dict))
            index = 1
            pid = f"custom_place_{index}"
            while pid in taken:
                index += 1
                pid = f"custom_place_{index}"
            return {"id": pid, "x": spec["x"], "y": spec["y"], "z": spec["z"], "range": spec["range"]}, None

        if "place" in payload:
            entry, err = _resolve_place(payload.get("place"), "place")
            if err:
                return None, err
            scope["places"] = [entry]
            if str(entry["id"]).startswith("custom_place_"):
                payload["place"] = entry["id"]
        elif task in ("build.structure", "build.design") and "anchor" in payload:
            anchor = payload.get("anchor")
            if not (isinstance(anchor, str) and anchor.strip() in ("center", "corner")):
                entry, err = _resolve_place(anchor, "anchor")
                if err:
                    return None, err
                if region_bounds is not None:
                    px, py, pz = float(entry["x"]), float(entry["y"]), float(entry["z"])
                    if not _point_in_box((px, py, pz), region_bounds):
                        return None, f"拒绝：锚点地点 {anchor} 不在区域 {region_label} 内"
                scope["places"] = [entry]
                if str(entry["id"]).startswith("custom_place_"):
                    payload["anchor"] = entry["id"]
        return (scope or None), None

    async def submit_task(
        self,
        task: Any,
        params: Any = None,
        *,
        task_id: str | None = None,
        requester: str = "",
        origin_kind: str = "",
        origin_ref: str = "",
        source: str = "user",
        priority: int | None = None,
        wait: bool = True,
    ) -> str:
        client = self._task_client()
        if client is None:
            return "没做成：现在没有能动的身体后端。"
        origin = str(source or "user").strip().lower()
        if origin not in ("user", "autonomous"):
            return "没做成：任务来源不对。"
        name = str(task or "").strip()
        if not name or len(name) > 64 or not TASK_NAME_RE.match(name):
            return f"没做成：这个任务名我不认识。{_INTERNAL_NOTE}"
        payload = {} if params is None else params
        if not isinstance(payload, dict):
            return f"没做成：参数格式不对。{_INTERNAL_NOTE}"
        try:
            canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        except (TypeError, ValueError):
            return f"没做成：参数没法处理。{_INTERNAL_NOTE}"
        if len(canonical) > 2000:
            return "没做成：参数太多了。"
        anchor = payload.get("anchor")
        anchor_is_relative = isinstance(anchor, str) and anchor.strip() in ("", "center", "corner")
        need_places = "place" in payload or ("anchor" in payload and not anchor_is_relative)
        place_list = await self.all_places() if need_places else None
        # 坐标型 region/place/anchor 会在这里被规范成自定义 scope 项并改写为对应 id；
        # goal / task_params / 审计仍保留模型传入的原始参数。
        exec_payload = dict(payload)
        scope, scope_error = self._resolve_task_scope(exec_payload, place_list=place_list, task=name)
        if scope_error:
            return f"{_plain_error(scope_error)}{_INTERNAL_NOTE}"
        tid = str(task_id or f"char-task-{uuid.uuid4().hex[:8]}").strip()
        if not tid or len(tid) > 128:
            return "没做成：任务编号不对。"
        goal = f"task:{name}" + (f" {canonical}" if canonical != "{}" else "")
        slot: dict[str, Any] = {"action": "proceed"}
        existing = self.tasks.get(tid)
        if existing is not None:
            if existing["goal"] != goal:
                return "没做成：这个编号已经用在别的事情上了。"
            if existing["status"] != "pending":
                return f"没做成：这件事已经在做了（{status_label(existing['status'])}）。"
        else:
            status = await self._read_status()
            if status is None or connection_state(status) != "connected":
                return "我现在不在线，做不了。"
            if status.get("dead") is True:
                return "我现在死了、还没复活，做不了。"
            if self.goals is not None:
                try:
                    slot = self.goals.check_task_slot(origin, name, payload)
                except Exception:  # noqa: BLE001
                    slot = {"action": "proceed"}
                if isinstance(slot, dict) and slot.get("action") == "queue":
                    queued = None
                    try:
                        queued = self.goals.enqueue_task(
                            origin, name, payload, description=task_label(name),
                            requester=requester or "unknown", origin_kind=origin_kind,
                            origin_ref=origin_ref, priority=priority or 0,
                        )
                    except Exception:  # noqa: BLE001
                        queued = None
                    if queued is not None and queued.ok:
                        return (
                            f"现在正忙，这件事已排入目标队列（第 {queued.position} 位），"
                            "等前面的目标完成后接着做。"
                        )
            submitted = self.tasks.submit(
                task_id=tid,
                source=origin,
                requester=requester or "unknown",
                goal=goal,
                action_scope="task",
                quantity=1,
                origin_kind=origin_kind,
                origin_ref=origin_ref,
            )
            if not submitted.ok:
                return _plain_error(submitted.message)
        started = self.tasks.start(tid, skill_version=SKILL_VERSIONS["task"])
        if not started.ok:
            return _plain_error(started.message)
        self.tasks.mark_step(tid, "intent:task_run", intent_emitted=True)
        attached = self.tasks.attach_run(tid, run_id=tid, task_name=name, task_params=canonical)
        if not attached.ok:
            self.tasks.fail(tid, attached.message or "绑定运行失败")
            return "没做成：没能开始这件事。"
        if self.goals is not None:
            try:
                self.goals.bind_task(
                    slot, task_id=tid, task_name=name, params=payload,
                    description=task_label(name), requester=requester or "unknown",
                    origin_kind=origin_kind, origin_ref=origin_ref,
                    source=origin, priority=priority or 0,
                )
            except Exception:  # noqa: BLE001
                pass
        self._audit({
            "kind": "character.task.started",
            "task_id": tid,
            "run_id": tid,
            "task": name,
            "params": canonical[:200],
            "scope": self._scope_summary(scope),
        })
        try:
            run_kwargs: dict[str, Any] = {"run_id": tid, "task": name, "params": exec_payload, "scope": scope}
            if priority is not None:
                run_kwargs["priority"] = priority
            result = await client.task_run(**run_kwargs)
        except PlayerClientTimeout:
            self.tasks.set_run_status(tid, "unknown")
            self._audit({"kind": "character.task.unknown", "task_id": tid, "reason": "timeout"})
            return await self._task_unknown(tid, "侧车受理超时")
        except PlayerClientUnavailable as exc:
            self.tasks.set_run_status(tid, "unknown")
            self._audit({"kind": "character.task.unknown", "task_id": tid, "reason": "unavailable"})
            return await self._task_unknown(tid, f"执行后端不可达：{exc}")
        except PlayerClientError as exc:
            self.tasks.apply_run_result(tid, status="failed", reason=str(exc))
            self._sync_goal_for_task(tid)
            self._audit({"kind": "character.task.failed", "task_id": tid, "reason": str(exc)})
            return f"没做成：提交被拒绝了。{_INTERNAL_NOTE}（{exc}）"
        if isinstance(result, dict) and result.get("ok") is True:
            run_status = str(result.get("status") or "running")
            self.tasks.set_run_status(tid, run_status)
            self._audit({
                "kind": "character.task.accepted",
                "task_id": tid,
                "run_id": tid,
                "task": name,
                "params": canonical[:200],
                "scope": self._scope_summary(scope),
            })
            if payload.get("dry_run") is True:
                # 勘察类任务（dry_run）只读且通常瞬间结束：短暂等结果，把备货报价直接返回给 LLM。
                text, _run = await self._wait_task_outcome(client, tid, tid, wait_seconds=2.0)
                if text:
                    return text
                return f"我正在勘察{task_label(name)}，马上就好。"
            if not wait:
                task = self.tasks.get(tid) or {
                    "task_id": tid, "task_name": name, "goal": goal, "status": "running",
                }
                return self._running_text(task, None)
            text, last_run = await self._wait_task_outcome(client, tid, tid)
            if text:
                return text
            task = self.tasks.get(tid) or {
                "task_id": tid, "task_name": name, "goal": goal, "status": "running",
            }
            return self._running_text(task, last_run)
        self.tasks.apply_run_result(tid, status="failed", reason="侧车未受理")
        self._sync_goal_for_task(tid)
        self._audit({"kind": "character.task.failed", "task_id": tid, "reason": "not_accepted"})
        return "没做成：后端没有受理这件事。"

    async def _wait_task_outcome(
        self, client: Any, task_id: str, run_id: str, *, wait_seconds: float | None = None
    ) -> tuple[str | None, dict[str, Any] | None]:
        """等任务结束/停下/被抢占，最多等 task_wait_seconds；返回（结果句或 None，最后一次运行状态）。"""

        wait = float(self.task_wait_seconds if wait_seconds is None else wait_seconds)
        if wait <= 0:
            return None, None
        deadline = self._monotonic() + wait
        interval = max(0.05, float(self.task_wait_poll_interval or 0.25))
        last_run: dict[str, Any] | None = None
        while True:
            try:
                data = await client.task_status()
            except (PlayerClientError, TimeoutError):
                break
            runs = data.get("runs") if isinstance(data, dict) else None
            run = None
            if isinstance(runs, list):
                run = next((r for r in runs if isinstance(r, dict) and r.get("run_id") == run_id), None)
            if run is None:
                break
            last_run = run
            task = self.tasks.get(task_id)
            if task is not None:
                await self._sync_run_state(task, run)
                task = self.tasks.get(task_id) or task
                if task["status"] in _SETTLED_STATUSES:
                    return self._outcome_text(task, run), run
                if task["status"] == "paused" and str(task.get("run_status") or "") in ("blocked", "suspended"):
                    return self._outcome_text(task, run), run
            if run.get("state") == "finished":
                task = self.tasks.get(task_id)
                if task is not None:
                    return self._outcome_text(task, run), run
            if self._monotonic() >= deadline:
                break
            await self._sleep(interval)
        task = self.tasks.get(task_id)
        if task is not None and (
            task["status"] in _SETTLED_STATUSES
            or (task["status"] == "paused" and str(task.get("run_status") or "") in ("blocked", "suspended"))
        ):
            return self._outcome_text(task, last_run), last_run
        return None, last_run

    def _outcome_text(self, task: dict[str, Any], run: dict[str, Any] | None = None) -> str:
        label = task_label(task.get("task_name") or task.get("goal"))
        status = str(task.get("status") or "")
        reason = str(task.get("reason") or "")
        result_data = run.get("result_data") if isinstance(run, dict) else None
        result_reason = str(
            (run.get("result_reason") if isinstance(run, dict) else "")
            or (run.get("cancelled") if isinstance(run, dict) else "")
            or reason
        )
        if status == "completed":
            detail = format_task_result_data(result_data, result_reason)
            return f"{label}做完了" + (f"\n{detail}" if detail else "")
        if status == "paused":
            if str(task.get("run_status") or "") == "suspended":
                return f"{label}被打断了，稍后会自动接着做。"
            detail = format_task_result_data(result_data, result_reason or "blocked")
            if not detail:
                detail = blocked_summary(result_data, result_reason or "blocked")
            return f"{label}停下了：{detail}"
        if status == "failed":
            return f"{label}没做成：{translate_reason(reason or result_reason)}"
        if status == "stopped":
            return f"{label}被叫停了。"
        return ""

    def _running_text(self, task: dict[str, Any], run: dict[str, Any] | None = None) -> str:
        label = task_label(task.get("task_name") or task.get("goal"))
        progress = _progress_text(run.get("progress")) if isinstance(run, dict) else ""
        if progress:
            return f"我正在做{label}，目前{progress}。做完或卡住我会告诉你。"
        return f"我开始做{label}了。做完或卡住我会告诉你。"

    async def _wait_run_finished(self, client: Any, run_id: str, timeout: float = 2.0, interval: float = 0.1) -> bool:
        """轮询后端运行状态，直到该运行结束或超时；用于 dry_run 勘察把报价即时带回。"""

        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            try:
                data = await client.task_status()
            except PlayerClientError:
                return False
            runs = data.get("runs") if isinstance(data, dict) else None
            run = None
            if isinstance(runs, list):
                run = next((r for r in runs if isinstance(r, dict) and r.get("run_id") == run_id), None)
            if run is not None and run.get("state") == "finished":
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(interval)

    async def _task_unknown(self, task_id: str, reason: str) -> str:
        task = self.tasks.get(task_id)
        if task is not None and task["status"] == "running":
            self.tasks.mark_unknown(task_id, reason)
        return f"受理结果未知（{reason}）；没有重发，我先核对一下后端状态。"

    async def task_status(self, task_id: str | None = None) -> str:
        if task_id:
            task = self.tasks.get(str(task_id).strip())
            if task is None:
                return "没找到这件事的记录。"
        else:
            task = self.tasks.active_task("user") or self.tasks.active_task("autonomous")
            if task is None:
                rows = self.tasks.list_tasks()
                task = rows[-1] if rows else None
            if task is None:
                return "现在没有正在做或最近做过的事。"
        tid = task["task_id"]
        notes: list[str] = []
        result_text = ""
        run_id = str(task.get("run_id") or "")
        if run_id:
            client = self._task_client()
            if client is None:
                notes.append("执行后端不支持任务状态查询")
            else:
                try:
                    data = await client.task_status()
                    runs = data.get("runs") if isinstance(data, dict) else None
                    run = None
                    if isinstance(runs, list):
                        run = next((r for r in runs if isinstance(r, dict) and r.get("run_id") == run_id), None)
                    if run is None:
                        notes.append("后端未找到该运行（可能已重启），不自动重发；请核对实际状态")
                    else:
                        run_reason = str(run.get("result_reason") or run.get("cancelled") or "")
                        sync_note = await self._sync_run_state(task, run)
                        if sync_note:
                            notes.append(sync_note)
                        result_text = format_task_result_data(run.get("result_data"), run_reason)
                        task = self.tasks.get(tid) or task
                    # 只读展示：自保反射暂停 / 抢占恢复 / 待处理缺料（不做 ack 或任何写动作）
                    suspended = data.get("suspended")
                    susp_entry = None
                    if isinstance(suspended, list):
                        for entry in suspended:
                            if not isinstance(entry, dict):
                                continue
                            if str(entry.get("run_id") or "") == run_id or entry.get("state") == "suspended":
                                susp_entry = entry
                                break
                    if susp_entry is not None:
                        notes.append("被自保反射暂停（威胁解除后自动恢复）")
                    for candidate in (run, susp_entry):
                        if not isinstance(candidate, dict):
                            continue
                        if str(candidate.get("state") or "") not in ("running", "finished"):
                            continue
                        attempts = candidate.get("attempts")
                        preempted = candidate.get("preempted")
                        if isinstance(attempts, bool) or isinstance(preempted, bool):
                            continue
                        try:
                            attempts_n = int(attempts or 0)
                            preempted_n = int(preempted or 0)
                        except (TypeError, ValueError):
                            continue
                        if attempts_n > 1 and preempted_n > 0:
                            notes.append(f"已从自保抢占恢复（第 {attempts_n} 次尝试）")
                            break
                    needs = data.get("needs")
                    if isinstance(needs, list) and needs:
                        summaries: list[str] = []
                        for need in needs:
                            if not isinstance(need, dict):
                                continue
                            text = need.get("summary")
                            if not (isinstance(text, str) and text.strip()):
                                req = need.get("request")
                                text = req.get("summary") if isinstance(req, dict) else None
                            if isinstance(text, str) and text.strip():
                                summaries.append(text.strip())
                        if summaries:
                            tail = f"（共 {len(summaries)} 条）" if len(summaries) > 3 else ""
                            notes.append("待处理缺料：" + "；".join(summaries[:3]) + tail)
                except PlayerClientError as exc:
                    notes.append(f"后端状态查询失败：{exc}")
        parts = [f"正在做的事：{task_label(task.get('task_name') or task.get('goal'))}（{status_label(task['status'])}）"]
        if task.get("reason"):
            parts.append(f"原因：{translate_reason(task.get('reason'))}")
        if task.get("last_verified_step"):
            parts.append(f"步骤：{task['last_verified_step']}")
        text = "；".join(parts)
        if result_text:
            text += "\n" + result_text
        goal_text = self._goal_text_for_task(tid)
        if goal_text:
            text += "\n" + goal_text
        if notes:
            text += "\n" + "；".join(notes)
        return text

    async def _sync_run_state(self, task: dict[str, Any], run: dict[str, Any]) -> str:
        """把后端运行结果回写到根任务（mc_task(status) 与后台轮询共用同一套规则）。"""

        tid = str(task["task_id"])
        run_id = str(task.get("run_id") or "")
        run_reason = str(run.get("result_reason") or run.get("cancelled") or "")
        if task["status"] not in ACTIVE_STATUSES:
            # 已叫停的任务只同步后端状态（running → cancelled），不改根任务状态
            if task["status"] == "stopped" and run.get("state") == "finished" and run.get("result_status"):
                result_status = str(run.get("result_status"))
                if str(task.get("run_status") or "") != result_status:
                    self.tasks.set_run_status(tid, result_status)
            self._sync_goal_for_task(tid, result_data=run.get("result_data"), result_reason=run_reason)
            return ""
        run_state = str(run.get("state") or "")
        if run_state == "suspended":
            if task["status"] == "running":
                self.tasks.pause(tid, "被更高优先级任务抢占，等待自动恢复")
                self.tasks.set_run_status(tid, "suspended")
                self._audit(
                    {
                        "kind": "character.task.suspended",
                        "task_id": tid,
                        "run_id": run_id,
                        "task": task.get("task_name"),
                    }
                )
            return ""
        if task["status"] == "paused" and str(task.get("run_status") or "") == "suspended" and run_state == "running":
            resumed = self.tasks.resume(tid, allowed=True)
            if resumed.ok:
                self.tasks.set_run_status(tid, "running")
                self._audit(
                    {
                        "kind": "character.task.resumed",
                        "task_id": tid,
                        "run_id": run_id,
                        "task": task.get("task_name"),
                    }
                )
            return ""
        if run.get("state") == "finished" and run.get("result_status"):
            # 已回写过的结果（例如 blocked → paused）不再重复回写，避免再次查询把 paused 改成 failed
            synced = (
                task["status"] != "running"
                and str(task.get("run_status") or "") == str(run.get("result_status"))
            )
            if not synced:
                applied = self.tasks.apply_run_result(
                    tid, status=str(run.get("result_status")), reason=run_reason,
                )
                if not applied.ok:
                    return f"状态回写未生效：{applied.message}"
                self._audit(
                    {
                        "kind": "character.task.finished",
                        "task_id": tid,
                        "run_id": run_id,
                        "task": task.get("task_name"),
                        "status": run.get("result_status"),
                        "reason": run_reason,
                        "progress": run.get("progress"),
                    }
                )
            if str(run.get("result_status") or "").lower() == "blocked":
                detail = blocked_summary(run.get("result_data"), run_reason)
                current = self.tasks.get(tid) or task
                if detail and detail != str(current.get("notify_detail") or ""):
                    self.tasks.set_notify_detail(tid, detail)
            goal_result = self._sync_goal_for_task(
                tid, result_data=run.get("result_data"), result_reason=run_reason,
            )
            await self._after_goal_sync(tid, goal_result)
            return ""
        self.tasks.set_run_status(tid, str(run.get("state") or "running"))
        self._audit_progress(tid, task, run)
        return ""

    def _audit_progress(self, task_id: str, task: dict[str, Any], run: dict[str, Any]) -> None:
        run_id = str(task.get("run_id") or run.get("run_id") or "")
        progress = run.get("progress")
        if not run_id or not isinstance(progress, dict) or not progress:
            return
        try:
            fingerprint = json.dumps(progress, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            return
        if self._audited_progress.get(run_id) == fingerprint:
            return
        self._audited_progress[run_id] = fingerprint
        self._audit(
            {
                "kind": "character.task.progress",
                "task_id": task_id,
                "run_id": run_id,
                "task": task.get("task_name"),
                "progress": progress,
            }
        )

    async def poll_task_runs(self) -> dict[str, dict[str, Any]] | None:
        """后台轮询后端运行状态并回写根任务；后端不可达或超时返回 None 跳过本轮。"""

        client = self._task_client()
        if client is None:
            return None
        try:
            data = await client.task_status()
        except (PlayerClientError, TimeoutError):
            return None
        runs = data.get("runs") if isinstance(data, dict) else None
        by_id: dict[str, dict[str, Any]] = {}
        if isinstance(runs, list):
            for run in runs:
                if isinstance(run, dict) and run.get("run_id"):
                    by_id[str(run["run_id"])] = run
        for task in self.tasks.list_tasks():
            run_id = str(task.get("run_id") or "")
            if not run_id or task["status"] not in ACTIVE_STATUSES + ("stopped",):
                continue
            run = by_id.get(run_id)
            if run is not None:
                await self._sync_run_state(task, run)
        await self._advance_active_goals()
        return by_id

    def _goal_target(self, task_id: str | None = None) -> dict[str, Any] | None:
        if self.goals is None:
            return None
        try:
            if task_id:
                goal = self.goals.goal_for_task(str(task_id).strip())
                if isinstance(goal, dict):
                    return goal
            return self.goals.active_goal("user") or self.goals.active_goal("autonomous")
        except Exception:  # noqa: BLE001
            return None

    async def task_template(
        self,
        template: Any,
        params: Any = None,
        *,
        requester: str = "",
        origin_kind: str = "",
        origin_ref: str = "",
        source: str = "user",
    ) -> str:
        """校验并展开管理员预定义组合模板，创建目标后立即提交第一步。"""

        if self.goals is None:
            return "现在没有可用的目标记录。"
        name = str(template or "").strip()
        if not name:
            return "拒绝：缺少模板名"
        client = self._task_client()
        if client is None:
            return "当前执行后端不支持任务目录，没法校验组合模板。"
        try:
            data = await client.task_catalog()
        except PlayerClientError as exc:
            return f"任务目录不可用，没法校验组合模板：{exc}"
        tasks = data.get("tasks") if isinstance(data, dict) else None
        if not isinstance(tasks, list):
            tasks = []
        raw_params = {} if params is None else params
        if not isinstance(raw_params, dict):
            return "拒绝：模板参数必须是对象"
        steps, description, err = expand_template(name, raw_params, tasks)
        if err or steps is None:
            return f"拒绝：{err or '模板展开失败'}"
        normalized, plan_err = validate_plan(steps, tasks)
        if plan_err or normalized is None:
            return f"拒绝：模板步骤不合法：{plan_err}"
        probe = dict(normalized[0].get("params") or {})
        _, scope_error = self._resolve_task_scope(probe, task=normalized[0].get("task"))
        if scope_error:
            reason_text = str(scope_error).strip()
            if reason_text.startswith("拒绝："):
                reason_text = reason_text[3:].strip()
            return f"拒绝：{reason_text}{_INTERNAL_NOTE}"
        try:
            result = self.goals.create_goal(
                description=description,
                source=source,
                priority=0,
                requester=requester or "unknown",
                origin_kind=origin_kind,
                origin_ref=origin_ref,
                steps=normalized,
                template=name,
                template_params=dict(raw_params),
                auto_advance=True,
            )
        except Exception:  # noqa: BLE001
            return "没启动模板：目标记录暂时不可用。"
        if not result.ok or not isinstance(result.goal, dict):
            return f"没启动模板：{result.message}"
        title = normalized[0].get("title") if normalized else ""
        if result.goal.get("status") == "queued":
            return (
                f"现在正忙，组合模板「{description}」已排入目标队列（第 {result.position} 位），"
                "等前面的目标完成后自动开始。"
            )
        launch = await self._advance_goal(result.goal["goal_id"])
        titles = " → ".join(step["title"] for step in normalized)
        tail = f"；{launch}" if launch else f"；第 1 步等待执行：{title}"
        return f"已启动组合模板「{description}」，共 {len(normalized)} 步：{titles}{tail}"

    async def task_resume(self, task_id: str | None = None) -> str:
        """恢复因自动补做耗尽而暂停的目标，继续原步骤。"""

        if self.goals is None:
            return "现在没有可恢复的目标记录。"
        goal = self._goal_target(task_id)
        if goal is None:
            return "现在没有暂停的目标。"
        if str(goal.get("status") or "") != "paused":
            return f"目标不是暂停状态（{status_label(goal.get('status'))}），不用恢复。"
        try:
            result = self.goals.resume_goal(goal["goal_id"])
        except Exception:  # noqa: BLE001
            return "没恢复成功：目标记录暂时不可用。"
        if not result.ok or not isinstance(result.goal, dict):
            return f"没恢复成功：{result.message}"
        steps = result.goal.get("steps") if isinstance(result.goal.get("steps"), list) else []
        try:
            index = int(result.goal.get("current_step") or 0)
        except (TypeError, ValueError):
            index = 0
        step = steps[index] if 0 <= index < len(steps) else None
        title = (step.get("title") if isinstance(step, dict) else "") or "当前步骤"
        launch = await self._advance_goal(goal["goal_id"])
        tail = f"；{launch}" if launch else "；当前步骤等待执行"
        return f"已恢复目标：{result.goal.get('description')}；继续第 {index + 1}/{max(1, len(steps))} 步 {title}{tail}"

    async def task_append(self, text: Any, task_id: str | None = None, *, replan: bool = True) -> str:
        """给当前目标追加一条要求；replan 时把等待中的计划步骤重新展开提交。"""

        if self.goals is None:
            return "现在没有可追加的目标记录。"
        goal = self._goal_target(task_id)
        if goal is None:
            return "现在没有进行中的目标，没处追加要求。"
        try:
            result = self.goals.append_requirement(goal["goal_id"], text, replan=replan)
        except Exception:  # noqa: BLE001
            return "没追加成功：目标记录暂时不可用。"
        if not result.ok:
            return f"没追加成功：{result.message}"
        out = f"已把要求记到当前目标上：{str(text or '').strip()[:80]}"
        if getattr(result, "replanned", False):
            launch = await self._advance_goal(goal["goal_id"])
            if launch:
                out += f"；{launch}"
        return out

    async def task_plan(self, plan: Any, task_id: str | None = None) -> str:
        """按任务目录校验并替换当前目标的计划步骤；不合法直接拒绝并说明原因。"""

        if self.goals is None:
            return "现在没有可修改的目标记录。"
        goal = self._goal_target(task_id)
        if goal is None:
            return "现在没有进行中的目标，不能改计划。"
        client = self._task_client()
        if client is None:
            return "当前执行后端不支持任务目录，没法校验计划。"
        try:
            data = await client.task_catalog()
        except PlayerClientError as exc:
            return f"任务目录不可用，没法校验计划：{exc}"
        tasks = data.get("tasks") if isinstance(data, dict) else None
        if not isinstance(tasks, list):
            tasks = []
        steps, err = validate_plan(plan, tasks)
        if err:
            return f"拒绝：计划不合法：{err}"
        try:
            result = self.goals.set_plan(goal["goal_id"], steps)
        except Exception:  # noqa: BLE001
            return "没改成计划：目标记录暂时不可用。"
        if not result.ok:
            return f"没改成计划：{result.message}"
        titles = " → ".join(step["title"] for step in steps)
        launch = await self._advance_goal(goal["goal_id"])
        tail = f"；{launch}" if launch else "；第 1 步等待执行"
        return f"计划已更新，共 {len(steps)} 步：{titles}{tail}"

    def stop(self, task_id: str | None = None) -> str:
        if task_id:
            task = self.tasks.get(task_id)
        else:
            # 不指定任务号时默认叫停用户任务，没有用户任务才叫停自主任务。
            task = self.tasks.active_task("user") or self.tasks.active_task("autonomous")
        if task is None:
            return "现在没有正在做的事。"
        if task["status"] not in ACTIVE_STATUSES:
            return f"这件事已经结束了（{status_label(task['status'])}），不用再叫停。"
        result = self.tasks.stop(task["task_id"])
        self._audit({"kind": "character.stop", "task_id": task["task_id"], "ok": bool(result.ok)})
        if not result.ok:
            return f"没叫停成功：{result.message}"
        self._stop_goal_for_task(task["task_id"], "用户叫停")
        if result.message:
            return f"已叫停，但{result.message}"
        return "已叫停。"

    # ------------------------------------------------------------------ L2 actions（ADR 0002 M3：LLM 到执行层）
    def _l2_client(self) -> Any | None:
        client = self.client
        for name in ("l2_actions", "l2_run"):
            if not callable(getattr(client, name, None)):
                return None
        return client

    async def l2_actions_text(self) -> str:
        client = self._l2_client()
        if client is None:
            return "当前执行后端不支持基本动作目录（需要 mcagent-body）"
        try:
            data = await client.l2_actions()
        except PlayerClientError as exc:
            return f"基本动作目录不可用：{exc}"
        actions = data.get("actions") if isinstance(data, dict) else None
        if not isinstance(actions, list) or not actions:
            return "暂无可用基本动作"
        lines = ["基本动作（用 mc_do(action=动作名, params={...}) 调用）："]
        for item in actions[:32]:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            params = item.get("params") if isinstance(item.get("params"), dict) else {}
            ptext = "、".join(f"{k}:{v}" for k, v in params.items()) or "无"
            lines.append(f"- {item['name']}：{item.get('summary') or ''}；参数：{ptext}")
        return "\n".join(lines)

    async def actions_catalog(self, category: str = "all") -> str:
        cat = str(category or "all").strip().lower()
        if cat == "actions":
            return await self.l2_actions_text()
        if cat == "tasks":
            return await self.task_catalog()
        parts = [await self.l2_actions_text(), "", await self.task_catalog()]
        return "\n".join(parts)

    @staticmethod
    def _xyz_point(raw: Any) -> tuple[float, float, float] | None:
        if not isinstance(raw, dict):
            return None
        values: list[float] = []
        for key in ("x", "y", "z"):
            value = raw.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
            number = float(value)
            if not math.isfinite(number):
                return None
            values.append(number)
        return values[0], values[1], values[2]

    def _region_scope_for_point(self, x: float, y: float, z: float) -> tuple[dict[str, Any] | None, str | None]:
        """为写/交互目标找最小覆盖的已登记区域，只下发这一块区域（fail-closed）。"""
        pc = getattr(self.config, "player_client", None)
        regions = list(getattr(pc, "regions", []) or [])
        px, py, pz = math.floor(x), math.floor(y), math.floor(z)
        hits: list[tuple[float, dict[str, Any]]] = []
        for region in regions:
            try:
                lo, hi = region["min"], region["max"]
                lx, ly, lz = float(lo["x"]), float(lo["y"]), float(lo["z"])
                hx, hy, hz = float(hi["x"]), float(hi["y"]), float(hi["z"])
            except (KeyError, TypeError, ValueError):
                continue
            if lx <= px <= hx and ly <= py <= hy and lz <= pz <= hz:
                volume = (hx - lx + 1) * (hy - ly + 1) * (hz - lz + 1)
                hits.append((volume, region))
        if not hits:
            available = "、".join(str(r.get("name")) for r in regions if isinstance(r, dict)) or "无"
            return None, (
                f"拒绝：目标 ({px}, {py}, {pz}) 不在已登记授权区域内（已登记区域：{available}），未执行动作"
            )
        hits.sort(key=lambda item: (item[0], str(item[1].get("name"))))
        region = hits[0][1]
        lo, hi = region["min"], region["max"]
        return {
            "regions": [{
                "id": str(region.get("name")),
                "min": {"x": float(lo["x"]), "y": float(lo["y"]), "z": float(lo["z"])},
                "max": {"x": float(hi["x"]), "y": float(hi["y"]), "z": float(hi["z"])},
            }]
        }, None

    async def _normalize_go_to_params(self, params: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        has_xyz = any(key in params for key in ("x", "y", "z"))
        place_name = params.get("place")
        if place_name is not None and has_xyz:
            return params, "拒绝：place 与 x/y/z 只能提供一种"
        out = dict(params)
        if place_name is not None:
            if not isinstance(place_name, str) or not place_name.strip():
                return params, "拒绝：place 必须是已登记地点名"
            name = place_name.strip()
            places = await self.all_places()
            found = next((p for p in places if str(p.get("name")) == name), None)
            if found is None:
                available = "、".join(str(p.get("name")) for p in places) or "无"
                return params, f"拒绝：未登记地点 {name}；已登记地点：{available}"
            point = self._xyz_point(found)
            if point is None:
                return params, f"拒绝：地点 {name} 坐标无效"
            out.pop("place", None)
            out.update({"x": point[0], "y": point[1], "z": point[2]})
            if "range" not in out:
                try:
                    rng = int(found.get("range", 1))
                except (TypeError, ValueError):
                    rng = 1
                out["range"] = max(1, rng)
        else:
            if not has_xyz or self._xyz_point(out) is None:
                return params, "拒绝：go_to 需要 x/y/z 坐标或 place（已登记地点）"
        if "range" in out:
            rng = out["range"]
            if isinstance(rng, bool) or not isinstance(rng, (int, float)) or rng != int(rng) or rng < 0:
                return params, "拒绝：range 必须为非负整数"
        return out, None

    async def _prepare_l2_call(
        self, action: str, params: dict[str, Any], status: dict[str, Any] | None
    ) -> tuple[dict[str, Any], dict[str, Any] | None, int | None, str | None]:
        """返回 (params, scope, timeout_ms, error)。写/交互目标必须在已登记授权区域内。"""
        call_params = dict(params)
        if action == "go_to":
            call_params, err = await self._normalize_go_to_params(call_params)
            if err:
                return call_params, None, None, err
            pc = getattr(self.config, "player_client", None)
            wait_ms = int(float(getattr(pc, "nav_timeout_seconds", 65.0)) * 1000)
            wait_ms = max(1000, min(600000, wait_ms))
            pos = self_position(status) if isinstance(status, dict) else None
            target = (float(call_params["x"]), float(call_params["y"]), float(call_params["z"]))
            max_distance = float(getattr(pc, "max_move_distance", 256.0))
            if pos is not None and distance(pos, target) > max_distance:
                return call_params, None, wait_ms, f"拒绝：目标距离超过上限 {max_distance:g} 格"
            return call_params, None, wait_ms, None
        if action in _L2_BLOCK_SCOPE_ACTIONS:
            raw = call_params.get("target") if isinstance(call_params.get("target"), dict) else call_params
            point = self._xyz_point(raw)
            if point is None:
                return call_params, None, None, f"拒绝：{action} 需要 x/y/z 坐标（且必须是数字）"
            scope, err = self._region_scope_for_point(point[0], point[1], point[2])
            if err:
                return call_params, None, None, err
            return call_params, scope, None, None
        if action == "craft":
            station = call_params.get("station")
            if station is not None:
                if not isinstance(station, dict):
                    return call_params, None, None, "拒绝：station 必须是 {x,y,z} 对象"
                point = self._xyz_point(station)
                if point is None:
                    return call_params, None, None, "拒绝：station 需要 x/y/z 坐标（且必须是数字）"
                scope, err = self._region_scope_for_point(point[0], point[1], point[2])
                if err:
                    return call_params, None, None, err
                return call_params, scope, None, None
        return call_params, None, None, None

    async def run_do(
        self,
        action: Any,
        params: Any = None,
        *,
        requester: str = "",
        origin_kind: str = "",
        origin_ref: str = "",
        source: str = "user",
        priority: int | None = None,
    ) -> str:
        """Unified LLM entry (mc_do): run one L2 basic action, or submit a registered task."""

        name = str(action or "").strip()
        if not name or len(name) > 64 or not TASK_NAME_RE.match(name):
            return f"没做成：这个动作/任务名我不认识。{_INTERNAL_NOTE}"
        payload = {} if params is None else params
        if not isinstance(payload, dict):
            return f"没做成：参数格式不对。{_INTERNAL_NOTE}"
        try:
            canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        except (TypeError, ValueError):
            return f"没做成：参数没法处理。{_INTERNAL_NOTE}"
        if len(canonical) > 2000:
            return "没做成：参数太多了。"
        if "." in name:
            return await self._submit_registered_task(
                name, payload, requester, origin_kind=origin_kind, origin_ref=origin_ref,
                source=source, priority=priority,
            )
        client = self._l2_client()
        if client is None:
            return "没做成：现在没有能动的身体后端。"
        try:
            data = await client.l2_actions()
        except PlayerClientError as exc:
            return f"没做成：基本动作目录读不到。{_INTERNAL_NOTE}（{exc}）"
        actions = data.get("actions") if isinstance(data, dict) else None
        names = [
            str(item.get("name"))
            for item in (actions if isinstance(actions, list) else [])
            if isinstance(item, dict) and item.get("name")
        ]
        if name not in names:
            # 无点任务名（防御性）：若在任务目录里也允许提交
            task_client = self._task_client()
            if task_client is not None:
                task_names, _ = await self._task_names(task_client)
                if task_names and name in task_names:
                    return await self.submit_task(
                        name, payload, requester=requester,
                        origin_kind=origin_kind, origin_ref=origin_ref,
                        source=source, priority=priority,
                    )
            available = "、".join(names) or "无"
            return (
                f"没做成：这个动作我不认识。{_INTERNAL_NOTE}"
                f"（未知基本动作 {name}；可用动作：{available}；任务名带点，如 woodcut.gather）"
            )
        if name == "observe":
            return await self.observe(payload.get("radius", 6), payload.get("block"))
        status = await self._read_status()
        if status is None or connection_state(status) != "connected":
            return "我现在不在线，做不了。"
        if status.get("dead") is True:
            return "我现在死了、还没复活，做不了。"
        prepared, scope, timeout_ms, prep_err = await self._prepare_l2_call(name, payload, status)
        if prep_err:
            return f"{_plain_error(prep_err)}{_INTERNAL_NOTE}"
        wait_ms = int(timeout_ms if timeout_ms is not None else _L2_DEFAULT_TIMEOUT_MS)
        wait_ms = max(1000, min(600000, wait_ms))
        verify: tuple[tuple[float, float, float], int] | None = None
        if name == "go_to":
            verify = (
                (float(prepared["x"]), float(prepared["y"]), float(prepared["z"])),
                int(prepared.get("range", 1)),
            )
        tid = f"char-do-{uuid.uuid4().hex[:8]}"
        goal = f"l2:{name}" + (f" {canonical[:480]}" if canonical != "{}" else "")
        if str(source or "user") == "user":
            active = self.tasks.active_task()
            if active is not None and str(active.get("source") or "") == "autonomous":
                # 单步动作不被自主任务挡住：先取消占用角色的自主任务，等执行层释放后再提交。
                self.tasks.stop(active["task_id"])
                self._stop_goal_for_task(active["task_id"], "被用户动作取消")
                self._audit(
                    {
                        "kind": "character.autonomous.cancelled_for_action",
                        "task_id": active["task_id"],
                        "action": name,
                    }
                )
                await self._wait_lease_clear()
        submitted = self.tasks.submit(
            task_id=tid,
            source="user" if str(source or "user") == "user" else "autonomous",
            requester=requester or "unknown",
            goal=goal,
            action_scope=f"l2:{name}",
            quantity=1,
        )
        if not submitted.ok:
            return f"拒绝：{submitted.message}"
        started = self.tasks.start(tid, skill_version=SKILL_VERSIONS["l2"])
        if not started.ok:
            return f"拒绝：{started.message}"
        self.tasks.mark_step(tid, f"intent:l2.{name}", intent_emitted=True)
        self._audit({"kind": "character.l2.started", "task_id": tid, "action": name})
        try:
            receipt = await client.l2_run(
                name, prepared, scope=scope, timeout_ms=wait_ms, timeout=wait_ms / 1000.0 + 5.0
            )
        except PlayerClientTimeout:
            return await self._l2_unknown_result(tid, name, "后端响应超时", verify)
        except PlayerClientUnavailable as exc:
            return await self._l2_unknown_result(tid, name, f"执行后端不可达：{exc}", verify)
        except PlayerClientError as exc:
            self.tasks.fail(tid, str(exc))
            self._audit({"kind": "character.l2.failed", "task_id": tid, "action": name, "reason": str(exc)[:120]})
            return f"没做成：这一步被后端拒绝了。{_INTERNAL_NOTE}（{exc}）"
        return await self._handle_l2_receipt(tid, name, receipt, verify)

    async def _submit_registered_task(
        self,
        name: str,
        payload: dict[str, Any],
        requester: str,
        *,
        origin_kind: str = "",
        origin_ref: str = "",
        source: str = "user",
        priority: int | None = None,
        wait: bool = True,
    ) -> str:
        client = self._task_client()
        if client is None:
            return "当前执行后端不支持任务（需要 mcagent-body）"
        task_names, err = await self._task_names(client)
        if err:
            return err
        if name not in (task_names or []):
            available = "、".join(task_names or []) or "无"
            return (
                f"没做成：这个任务现在做不了。{_INTERNAL_NOTE}"
                f"（未注册或未启用的任务 {name}；可用任务：{available}）"
            )
        return await self.submit_task(
            name, payload, requester=requester, origin_kind=origin_kind, origin_ref=origin_ref,
            source=source, priority=priority,
        )

    async def task_names(self) -> list[str]:
        client = self._task_client()
        if client is None:
            return []
        names, err = await self._task_names(client)
        return [] if err else list(names or [])

    async def _wait_lease_clear(self, timeout: float = 3.0) -> bool:
        """等执行层释放角色租约（取消自主任务后给单步动作让路）。"""

        if not callable(getattr(self.client, "task_status", None)):
            return True
        deadline = self._monotonic() + max(0.0, timeout)
        while True:
            try:
                data = await self.client.task_status()
            except PlayerClientError:
                return False
            lease = data.get("lease") if isinstance(data, dict) else None
            if not lease:
                return True
            if self._monotonic() >= deadline:
                return False
            await self._sleep(0.1)

    async def _task_names(self, client: Any) -> tuple[list[str] | None, str]:
        try:
            data = await client.task_catalog()
        except PlayerClientError as exc:
            return None, f"任务目录不可用：{exc}"
        tasks = data.get("tasks") if isinstance(data, dict) else None
        if not isinstance(tasks, list):
            return [], ""
        return [str(item.get("name")) for item in tasks if isinstance(item, dict) and item.get("name")], ""

    async def _l2_unknown_result(
        self,
        task_id: str,
        action: str,
        reason: str,
        verify: tuple[tuple[float, float, float], int] | None = None,
    ) -> str:
        marked = self.tasks.mark_unknown(task_id, reason[:160])
        self._audit({"kind": "character.l2.unknown", "task_id": task_id, "action": action, "reason": reason[:120]})
        if not marked.ok:
            return "这一步已经被叫停或结束了。"
        if verify is not None:
            return await self._verify_unknown(task_id, verify[0], verify[1])
        return f"结果不确定（{reason}）。没有重发，先看看现在的实际情况再决定。"

    async def _handle_l2_receipt(
        self,
        task_id: str,
        action: str,
        receipt: Any,
        verify: tuple[tuple[float, float, float], int] | None = None,
    ) -> str:
        if not isinstance(receipt, dict):
            self.tasks.fail(task_id, "invalid_receipt")
            return "没做成：结果看不懂。"
        task = self.tasks.get(task_id)
        stopped = task is not None and task["status"] == "stopped"
        ok = receipt.get("ok") is True
        summary = str(receipt.get("summary") or "").strip()
        reason = str(receipt.get("reason") or "").strip() or "unknown_error"
        data = receipt.get("data")
        if ok:
            if stopped:
                self._audit({"kind": "character.l2.stopped", "task_id": task_id, "action": action})
                return "这一步被叫停了。"
            self.tasks.complete(task_id, completed=1, remaining=0)
            self._audit({"kind": "character.l2.completed", "task_id": task_id, "action": action})
            head = summary or "做完了"
            detail = self._compact_l2_data(data)
            return head + (f"\n{detail}" if detail else "")
        if stopped or (reason == "interrupted" and action not in _L2_MUTATING_ACTIONS):
            if not stopped:
                self.tasks.fail(task_id, reason)
            self._audit({"kind": "character.l2.interrupted", "task_id": task_id, "action": action, "reason": reason})
            return f"被打断了：{translate_reason(reason)}" + (f"（{summary}）" if summary else "")
        if reason in ("timeout", "interrupted") and action in _L2_MUTATING_ACTIONS:
            return await self._l2_unknown_result(task_id, action, reason)
        if action == "go_to" and reason == "timeout":
            return await self._l2_unknown_result(task_id, action, reason, verify)
        self.tasks.fail(task_id, reason)
        self._audit({"kind": "character.l2.failed", "task_id": task_id, "action": action, "reason": reason[:120]})
        bits = []
        if isinstance(data, dict):
            if data.get("required"):
                bits.append(f"需要{tool_label(data['required'])}")
            if data.get("detail"):
                bits.append(str(data["detail"])[:200])
            if isinstance(data.get("extra"), dict):
                bits.append(self._compact_l2_data(data["extra"], limit=200))
        extra = "；".join(bit for bit in bits if bit)
        tail = f"（内部提示：{extra}）" if extra else ""
        return f"没做成：{translate_reason(reason)}{tail}"

    @staticmethod
    def _compact_l2_data(data: Any, limit: int = 1200) -> str:
        if data is None:
            return ""
        try:
            text = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        except (TypeError, ValueError):
            return ""
        if text in ("{}", "[]", "null"):
            return ""
        if len(text) > limit:
            return text[: limit - 1] + "…"
        return text

    async def observe(self, radius: Any = 6, block: Any = None) -> str:
        """Read-only observation (L2 observe): status, inventory, nearby blocks/landmarks and entities."""

        try:
            r = float(radius)
        except (TypeError, ValueError):
            return "拒绝：radius 必须是数字"
        if not math.isfinite(r) or r <= 0 or r > 32:
            return "拒绝：radius 必须在 0–32 之间"
        filter_name = ""
        if block is not None and not isinstance(block, bool) and str(block).strip() != "":
            if not isinstance(block, str):
                return "拒绝：block 必须是方块名（如 oak_log）"
            filter_name = block.strip().lower()
            if not OBSERVE_BLOCK_NAME_RE.match(filter_name):
                return "拒绝：block 必须是方块名（如 oak_log）"
        client = self._l2_client()
        if client is None:
            return "当前执行后端不支持 L2 观察（需要 mcagent-body）"
        payload: dict[str, Any] = {"radius": r}
        if filter_name:
            payload["block"] = filter_name
        try:
            receipt = await client.l2_run("observe", payload, timeout_ms=15000, timeout=20.0)
        except PlayerClientTimeout:
            return "观察超时，未拿到当前状态，请稍后再试"
        except PlayerClientUnavailable as exc:
            return f"观察失败：执行后端不可达（{exc}）"
        except PlayerClientError as exc:
            return f"观察失败：{exc}"
        if not isinstance(receipt, dict) or receipt.get("ok") is not True:
            reason = receipt.get("reason") if isinstance(receipt, dict) else None
            return f"观察失败：{reason or 'unknown_error'}"
        data = receipt.get("data") if isinstance(receipt.get("data"), dict) else {}
        status = data.get("status") if isinstance(data.get("status"), dict) else {}
        inventory = data.get("inventory") if isinstance(data.get("inventory"), dict) else {}
        entities = data.get("entities") if isinstance(data.get("entities"), list) else []
        near = data.get("near") if isinstance(data.get("near"), dict) else None
        visible_blocks = data.get("visible_blocks") if isinstance(data.get("visible_blocks"), list) else None
        raw_kinds = data.get("visible_kinds")
        visible_kinds = raw_kinds if isinstance(raw_kinds, int) and not isinstance(raw_kinds, bool) else None
        landmarks = data.get("landmarks") if isinstance(data.get("landmarks"), list) else None
        truncated = data.get("truncated") is True

        lines: list[str] = [format_status(status)]
        if near is not None:
            lines.append(
                f"脚边：下 {near.get('below', '未知')}，腿 {near.get('legs', '未知')}，头 {near.get('head', '未知')}"
            )
        if visible_blocks is not None:
            kinds = visible_kinds if visible_kinds is not None else len(visible_blocks)
            scope = f"半径 {r:g} 格" + (f"，只看 {filter_name}" if filter_name else "")
            title = f"可见方块（{scope}，共 {kinds} 种）："
            entries = []
            for entry in visible_blocks[:OBSERVE_MAX_BLOCKS]:
                if not isinstance(entry, dict):
                    continue
                nearest = entry.get("nearest")
                entries.append(
                    f"{entry.get('name', 'unknown')} ×{entry.get('count', 0)}"
                    f"（最近 {nearest if nearest is not None else '未知'} 格）"
                )
            if entries:
                more = f"…共 {kinds} 种" if kinds > len(entries) else ""
                lines.append(title + "；".join(entries) + more)
            else:
                lines.append(title + "未看到")
        if landmarks is not None:
            labels = [LANDMARK_LABELS.get(str(item), str(item)) for item in landmarks]
            lines.append("附近地标（32 格内）：" + ("、".join(labels) if labels else "未看到"))
        lines.extend(format_observe_inventory(inventory))
        lines.append(f"附近实体（半径 {r:g} 格）：{len(entities)} 个")
        if entities:
            parts = []
            for ent in entities[:OBSERVE_MAX_ENTITIES]:
                if not isinstance(ent, dict):
                    continue
                ent_name = str(ent.get("name") or "unknown")
                dist = ent.get("distance")
                health = ent.get("health")
                tail = ""
                if isinstance(health, (int, float)) and not isinstance(health, bool):
                    tail = f"（生命 {health}）"
                parts.append(f"{ent_name} 距离 {dist if dist is not None else '未知'} 格{tail}")
            if parts:
                more = f"…共 {len(entities)} 个" if len(entities) > OBSERVE_MAX_ENTITIES else ""
                lines.append("- " + "；".join(parts) + more)
        if truncated:
            lines.append("（部分内容超出上限，已截断）")
        block_kinds = visible_kinds if visible_kinds is not None else len(visible_blocks or [])
        self._audit({
            "kind": "character.observe",
            "radius": r,
            "entities": len(entities),
            "block_kinds": block_kinds,
            "truncated": truncated,
        })
        return clamp_observe_text(lines)
