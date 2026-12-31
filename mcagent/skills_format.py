"""纯文本格式化与坐标解析辅助（从 ``skills.py`` 拆出的模块级纯函数与常量）。

本模块不依赖 ``skills.py``，只包含无状态的纯函数及其用到的正则/常量，
由 ``skills.py`` 导入并对外保持同名可用。
"""

from __future__ import annotations

import math
import re
import time
from typing import Any

from .player_client import connection_state

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_COORD_SPLIT_RE = re.compile(r"[,\s]+")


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
    "barrel": "木桶",
    "shulker_box": "潜影盒",
    "crops": "农田",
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
