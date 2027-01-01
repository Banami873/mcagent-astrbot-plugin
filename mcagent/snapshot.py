"""统一接地快照：每次模型请求前拼一段事实文本，作为唯一的注入通道。

只写执行层和模组真实读到的内容，读不到写未知或暂无，不猜。各 section 固定顺序、
固定格式，单块文本便于保持提示缓存有效。快照只用于当轮上下文，不写入对话历史。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from .labels import TASK_LABELS, status_label
from .notifications import blocked_summary
from .sanitize import translate_reason
from .places import place_line
from .player_client import connection_state, self_position
from .skills import _progress_text, region_parts

SNAPSHOT_HEADER = "【统一接地快照（插件自动提供，每轮更新，不是用户说的话）】"
SNAPSHOT_STATUS_TIMEOUT = 0.8
SNAPSHOT_INVENTORY_TIMEOUT = 0.8
SNAPSHOT_OBSERVE_RADIUS = 4
SNAPSHOT_OBSERVE_TIMEOUT = 1.0
SNAPSHOT_PLACES_TIMEOUT = 0.8
SNAPSHOT_LEDGER_TIMEOUT = 0.8
SNAPSHOT_TASK_TIMEOUT = 0.8
SNAPSHOT_MAX_ITEM_KINDS = 8
SNAPSHOT_MAX_BLOCKS = 6
SNAPSHOT_MAX_ENTITIES = 6
SNAPSHOT_MAX_PLACES = 8
SNAPSHOT_MAX_LEDGER = 6
SNAPSHOT_MAX_LEDGER_ITEMS = 5

_STORAGE_CATEGORY_LABELS = {
    "general": "通用",
    "food": "食物",
    "wood": "木材",
    "stone": "石土",
    "ores": "矿物",
    "valuables": "贵重品",
    "equipment": "装备工具",
    "mob_drops": "生物掉落",
    "misc": "杂物",
}
STALE_PAUSED_SECONDS = 1800.0

_STATE_LABELS = {
    "connected": "在线",
    "connecting": "连接中",
    "manual_exit": "已主动下线",
    "disconnected": "已断线（会自动重连）",
    "unknown": "状态未知",
}

_LANDMARK_LABELS = {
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

_HOSTILE_NAMES = frozenset({
    "zombie", "husk", "drowned", "skeleton", "stray", "creeper", "spider", "cave_spider",
    "enderman", "endermite", "witch", "slime", "magma_cube", "blaze", "ghast", "phantom",
    "pillager", "vindicator", "evoker", "ravager", "vex", "guardian", "elder_guardian",
    "shulker", "silverfish", "warden", "hoglin", "zoglin", "piglin_brute",
})


def _as_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _as_float(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _safe_status_label(value: Any) -> str:
    label = status_label(value)
    return label if label and not label.isascii() else "状态未知"


def _task_label(task: dict[str, Any]) -> str:
    """给快照用的任务中文名：查不到映射时也不暴露内部任务名。"""

    raw = str(task.get("task_name") or "").strip()
    if not raw:
        goal = str(task.get("goal") or "").strip()
        if goal.startswith("task:"):
            raw = goal[5:].split(" ", 1)[0].strip()
    return TASK_LABELS.get(raw, "这件事")


async def _fetch_status(skills: Any) -> dict[str, Any] | None:
    probe = getattr(skills, "probe_status", None) if skills is not None else None
    if not callable(probe):
        return None
    try:
        status = await asyncio.wait_for(
            probe(timeout=SNAPSHOT_STATUS_TIMEOUT), timeout=SNAPSHOT_STATUS_TIMEOUT + 0.2
        )
    except Exception:  # noqa: BLE001
        return None
    return status if isinstance(status, dict) else None


async def _fetch_inventory(skills: Any) -> dict[str, Any] | None:
    client = getattr(skills, "client", None) if skills is not None else None
    inventory = getattr(client, "inventory", None)
    if not callable(inventory):
        return None
    try:
        data = await asyncio.wait_for(inventory(), timeout=SNAPSHOT_INVENTORY_TIMEOUT)
    except Exception:  # noqa: BLE001
        return None
    return data if isinstance(data, dict) else None


async def _fetch_observe(skills: Any) -> dict[str, Any] | None:
    client = getattr(skills, "client", None) if skills is not None else None
    l2_run = getattr(client, "l2_run", None)
    if not callable(l2_run):
        return None
    try:
        receipt = await asyncio.wait_for(
            l2_run(
                "observe",
                {"radius": SNAPSHOT_OBSERVE_RADIUS},
                timeout_ms=900,
                timeout=0.9,
            ),
            timeout=SNAPSHOT_OBSERVE_TIMEOUT,
        )
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(receipt, dict) or receipt.get("ok") is not True:
        return None
    data = receipt.get("data")
    return data if isinstance(data, dict) else None


async def _fetch_places(skills: Any, places: Any, loaded: bool) -> list[dict[str, Any]] | None:
    if loaded:
        if not isinstance(places, list):
            return None
        return [item for item in places if isinstance(item, dict)]
    all_places = getattr(skills, "all_places", None) if skills is not None else None
    if not callable(all_places):
        return None
    try:
        items = await asyncio.wait_for(all_places(), timeout=SNAPSHOT_PLACES_TIMEOUT)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(items, list):
        return None
    return [item for item in items if isinstance(item, dict)]


async def _fetch_ledger(skills: Any) -> list[dict[str, Any]] | None:
    client = getattr(skills, "client", None) if skills is not None else None
    storage_ledger = getattr(client, "storage_ledger", None)
    if not callable(storage_ledger):
        return None
    try:
        data = await asyncio.wait_for(storage_ledger(), timeout=SNAPSHOT_LEDGER_TIMEOUT)
    except Exception:  # noqa: BLE001
        return None
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return None
    return [item for item in items if isinstance(item, dict)]


def _render_storage_ledger(items: list[dict[str, Any]] | None) -> str:
    lines = ["【仓储台账】"]
    if items is None:
        lines.append("- 仓储台账：未知（读不到执行层台账）")
        return "\n".join(lines)
    if not items:
        lines.append("- 仓储台账：暂无（打开或存取过的容器会自动记下）")
        return "\n".join(lines)
    for item in items[:SNAPSHOT_MAX_LEDGER]:
        label = str(item.get("label") or "").strip() or "容器"
        category = str(item.get("category") or "general")
        category_label = _STORAGE_CATEGORY_LABELS.get(category, category)
        contents = item.get("lastContents") if isinstance(item.get("lastContents"), dict) else None
        if contents:
            parts = []
            for name, count in list(contents.items())[:SNAPSHOT_MAX_LEDGER_ITEMS]:
                parts.append(f"{name}×{count}")
            content_text = "、".join(parts)
            if len(contents) > len(parts):
                content_text += f" 等 {len(contents)} 种"
        else:
            content_text = "内容未记录"
        seen = str(item.get("lastSeenAt") or "").strip()
        seen_text = f"，最近查看 {seen[:16].replace('T', ' ')} UTC" if seen else ""
        lines.append(
            f"- {label}（{category_label}）：({item.get('x')}, {item.get('y')}, {item.get('z')})"
            f" 有 {content_text}{seen_text}"
        )
    if len(items) > SNAPSHOT_MAX_LEDGER:
        lines.append(f"  …共 {len(items)} 个")
    return "\n".join(lines)


async def _fetch_task_status(skills: Any) -> dict[str, Any] | None:
    client = getattr(skills, "client", None) if skills is not None else None
    task_status = getattr(client, "task_status", None)
    if not callable(task_status):
        return None
    try:
        data = await asyncio.wait_for(task_status(), timeout=SNAPSHOT_TASK_TIMEOUT)
    except Exception:  # noqa: BLE001
        return None
    return data if isinstance(data, dict) else None


def _render_self(status: Any) -> str:
    lines = ["【角色自身】"]
    if not isinstance(status, dict) or not status:
        lines.extend([
            "- 在线状态：未知",
            "- 位置：未知",
            "- 生命：未知；饥饿：未知",
            "- 主手：未知",
            "- 是否死亡：未知",
        ])
        return "\n".join(lines)
    state = connection_state(status)
    state_label = _STATE_LABELS.get(state, "状态未知")
    if state != "connected":
        lines.extend([
            f"- 在线状态：{state_label}",
            "- 位置：未知",
            "- 生命：未知；饥饿：未知",
            "- 主手：未知",
            "- 是否死亡：未知",
        ])
        return "\n".join(lines)
    me = status.get("self") if isinstance(status.get("self"), dict) else {}
    pos = self_position(status)
    pos_text = f"({pos[0]:.1f}, {pos[1]:.1f}, {pos[2]:.1f})" if pos else "未知"
    health = me.get("health")
    food = me.get("food")
    dead = status.get("dead")
    lines.append(f"- 在线状态：{state_label}")
    lines.append(f"- 位置：{pos_text}")
    lines.append(
        f"- 生命：{health if health is not None else '未知'}；"
        f"饥饿：{food if food is not None else '未知'}"
    )
    if dead is True:
        lines.append("- 主手：未知")
        lines.append("- 是否死亡：是（已经死亡、还没复活）")
    else:
        held = me.get("held") if isinstance(me.get("held"), dict) else None
        if held and held.get("name"):
            count = held.get("count")
            held_text = f"{held.get('name')}" + (f" ×{count}" if count is not None else "")
        else:
            held_text = "空手"
        death_text = "未知" if dead is None else ("是" if dead else "否")
        lines.append(f"- 主手：{held_text}")
        lines.append(f"- 是否死亡：{death_text}")
    return "\n".join(lines)


def _render_inventory(data: Any, connected: bool) -> str:
    lines = ["【随身】"]
    if not connected:
        lines.append("- 背包：未知（角色不在线）")
        return "\n".join(lines)
    if not isinstance(data, dict) or (
        not isinstance(data.get("items"), list) and data.get("total_count") is None
    ):
        lines.append("- 背包：未知")
        return "\n".join(lines)
    items = data.get("items") if isinstance(data.get("items"), list) else []
    totals: dict[str, int] = {}
    order: list[str] = []
    for entry in items:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        if name not in totals:
            order.append(name)
            totals[name] = 0
        totals[name] += _as_int(entry.get("count"))
    total = data.get("total_count")
    if total is None:
        total = sum(totals.values())
    if not order:
        lines.append("- 背包：空" + (f"（共 {total} 件）" if _as_int(total) > 0 else ""))
        return "\n".join(lines)
    shown = order[:SNAPSHOT_MAX_ITEM_KINDS]
    parts = [f"{name} ×{totals[name]}" for name in shown]
    if len(order) > len(shown):
        tail = f"…等共 {len(order)} 种"
    else:
        tail = f"共 {len(order)} 种"
    lines.append(f"- 背包：共 {total} 件；" + "、".join(parts) + f"（{tail}）")
    return "\n".join(lines)


def _entity_kind(entity: dict[str, Any]) -> str:
    name = str(entity.get("name") or "").strip().lower()
    kind = str(entity.get("type") or "").strip().lower()
    if kind == "player":
        return "player"
    if kind == "hostile" or (kind in ("", "mob") and name in _HOSTILE_NAMES):
        return "hostile"
    return "other"


def _render_entities(entities: list[Any]) -> str:
    rows: list[tuple[str, str]] = []
    for entity in entities:
        if not isinstance(entity, dict):
            continue
        name = str(entity.get("name") or "未知").strip() or "未知"
        dist = entity.get("distance")
        piece = name + (f" 距离 {dist} 格" if dist is not None else "")
        health = entity.get("health")
        if isinstance(health, (int, float)) and not isinstance(health, bool):
            piece += f"（生命 {health}）"
        rows.append((_entity_kind(entity), piece))
    if not rows:
        return "- 附近实体：没看到"
    total = len(rows)
    shown = rows[:SNAPSHOT_MAX_ENTITIES]
    groups: dict[str, list[str]] = {"hostile": [], "player": [], "other": []}
    for kind, piece in shown:
        groups[kind].append(piece)
    parts: list[str] = []
    if groups["hostile"]:
        parts.append("敌对生物：" + "、".join(groups["hostile"]))
    if groups["player"]:
        parts.append("玩家：" + "、".join(groups["player"]))
    if groups["other"]:
        parts.append("其他：" + "、".join(groups["other"]))
    more = f"…共 {total} 个" if total > len(shown) else ""
    return "- 附近实体：" + "；".join(parts) + more


def _render_regions_line(config: Any) -> str:
    """已登记授权区域/禁区一行：让模型在普通对话里也知道区域名和范围。"""

    pc = getattr(config, "player_client", None) if config is not None else None
    if pc is None:
        return "- 已授权区域：未知"
    regions = getattr(pc, "regions", None)
    if not isinstance(regions, list):
        return "- 已授权区域：未知"
    whitelist = bool(getattr(pc, "regions_whitelist", True))
    parts = region_parts(regions)
    if whitelist:
        if not parts:
            return "- 已授权区域：暂无（白名单模式，未登记任何区域）"
        return "- 已授权区域（任务参数 region 可填区域名）：" + "、".join(parts)
    if not parts:
        return "- 已授权区域：无禁区（黑名单模式，可用任意坐标范围）"
    return "- 已登记禁区（黑名单模式，这些范围不能操作）：" + "、".join(parts)


def _render_surroundings(
    observed: Any,
    connected: bool,
    places: list[dict[str, Any]] | None,
    config: Any = None,
) -> str:
    lines = ["【周围】"]
    if not connected:
        lines.append("- 周围环境：未知（角色不在线，未查看）")
    elif not isinstance(observed, dict):
        lines.append("- 周围环境：未查看（观察接口不可用或超时）")
    else:
        near = observed.get("near")
        if isinstance(near, dict):
            lines.append(
                f"- 脚边：下 {near.get('below', '未知')}，"
                f"腿 {near.get('legs', '未知')}，头 {near.get('head', '未知')}"
            )
        else:
            lines.append("- 脚边：未知")
        blocks = observed.get("visible_blocks")
        if isinstance(blocks, list):
            entries: list[str] = []
            for entry in blocks[:SNAPSHOT_MAX_BLOCKS]:
                if not isinstance(entry, dict):
                    continue
                name = entry.get("name") or "未知"
                count = entry.get("count")
                nearest = entry.get("nearest")
                piece = f"{name} ×{count}" if count is not None else str(name)
                if nearest is not None:
                    piece += f"（最近 {nearest} 格）"
                entries.append(piece)
            raw_kinds = observed.get("visible_kinds")
            kinds = raw_kinds if isinstance(raw_kinds, int) and not isinstance(raw_kinds, bool) else len(blocks)
            scope = f"半径 {SNAPSHOT_OBSERVE_RADIUS} 格"
            if entries:
                more = f"…共 {kinds} 种" if kinds > len(entries) else ""
                lines.append(f"- 周围方块（{scope}）：" + "；".join(entries) + more)
            else:
                lines.append(f"- 周围方块（{scope}）：未看到")
        else:
            lines.append("- 周围方块：未知")
        landmarks = observed.get("landmarks")
        if isinstance(landmarks, list):
            labels = [_LANDMARK_LABELS.get(str(item), str(item)) for item in landmarks]
            lines.append("- 附近地标：" + ("、".join(labels) if labels else "未看到"))
        else:
            lines.append("- 附近地标：未知")
        entities = observed.get("entities")
        if isinstance(entities, list):
            lines.append(_render_entities(entities))
        else:
            lines.append("- 附近实体：未知")
    if places is None:
        lines.append("- 已登记地点：未知")
    elif not places:
        lines.append("- 已登记地点：暂无")
    else:
        lines.append("- 已登记地点：")
        for place in places[:SNAPSHOT_MAX_PLACES]:
            lines.append("  " + place_line(place))
        if len(places) > SNAPSHOT_MAX_PLACES:
            lines.append(f"  …共 {len(places)} 个")
    lines.append(_render_regions_line(config))
    return "\n".join(lines)


def _task_rows(mgr: Any) -> list[dict[str, Any]] | None:
    if mgr is None:
        return None
    list_tasks = getattr(mgr, "list_tasks", None)
    if not callable(list_tasks):
        return None
    try:
        rows = list_tasks()
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(rows, list):
        return None
    return [row for row in rows if isinstance(row, dict)]


def _find_run(task_data: Any, run_id: str) -> dict[str, Any] | None:
    if not isinstance(task_data, dict) or not run_id:
        return None
    runs = task_data.get("runs")
    if not isinstance(runs, list):
        return None
    for run in runs:
        if isinstance(run, dict) and str(run.get("run_id") or "") == run_id:
            return run
    return None


def _step_title(step: dict[str, Any]) -> str:
    task = str(step.get("task") or "")
    return str(step.get("title") or TASK_LABELS.get(task, "这件事"))


def _goal_summary(goals: Any, config: Any = None) -> tuple[str, str, str]:
    """把当前目标、计划与步骤渲染成快照的三行值；读不到时如实写暂无。"""

    if goals is None:
        return "暂无", "暂无计划", "暂无"
    try:
        goal = goals.active_goal("user") or goals.active_goal("autonomous")
        queued = goals.queued_goals()
        queued_count = len(queued) if isinstance(queued, list) else 0
    except Exception:  # noqa: BLE001
        return "暂无", "暂无计划", "暂无"
    if not isinstance(goal, dict):
        if queued_count:
            return f"暂无（有 {queued_count} 个目标排队）", "暂无计划", "暂无"
        return "暂无", "暂无计划", "暂无"
    description = str(goal.get("description") or "").strip() or "未命名目标"
    source = str(goal.get("source") or "")
    source_label = "自主目标" if source == "autonomous" else "用户目标"
    goal_text = f"{description}（{source_label}，{status_label(goal.get('status'))}）"
    if queued_count:
        goal_text += f"；另有 {queued_count} 个目标排队"
    requirements = goal.get("requirements") if isinstance(goal.get("requirements"), list) else []
    notes = []
    for item in requirements[-3:]:
        text = item.get("text") if isinstance(item, dict) else item
        if str(text or "").strip():
            notes.append(str(text).strip())
    if notes:
        goal_text += "；追加要求：" + "；".join(notes)
    steps = goal.get("steps") if isinstance(goal.get("steps"), list) else []
    if not steps:
        return goal_text, "暂无计划", "暂无"
    parts = []
    for index, step in enumerate(steps, 1):
        if not isinstance(step, dict):
            continue
        parts.append(f"{index}.{_step_title(step)}（{status_label(step.get('status'))}）")
    plan_text = f"共 {len(steps)} 步：" + " → ".join(parts)
    try:
        current_index = int(goal.get("current_step") or 0)
    except (TypeError, ValueError):
        current_index = 0
    current = steps[current_index] if 0 <= current_index < len(steps) else None
    if not isinstance(current, dict):
        return goal_text, plan_text, "暂无"
    step_text = f"第 {current_index + 1}/{len(steps)} 步：{_step_title(current)}（{status_label(current.get('status'))}）"
    following = None
    for step in steps[current_index + 1:]:
        if isinstance(step, dict) and str(step.get("status") or "") == "pending":
            following = step
            break
    step_text += f"；下一步：{_step_title(following)}" if following is not None else "；下一步：暂无"
    blocked = (
        str(goal.get("status") or "") == "paused"
        or str(current.get("status") or "") in ("blocked", "failed")
    )
    if blocked:
        reason = str(current.get("reason") or goal.get("reason") or "").strip()
        step_text += "；卡在：" + (translate_reason(reason, config) if reason else "条件不满足")
    else:
        step_text += "；卡在：暂无"
    attempts = _as_int(current.get("attempts"))
    if attempts > 0:
        step_text += f"；尝试 {attempts} 次"
    repairs = goal.get("repairs") if isinstance(goal.get("repairs"), list) else []
    if repairs and isinstance(repairs[-1], dict):
        last = repairs[-1]
        action = str(last.get("action") or "")
        note = str(last.get("note") or "").strip()
        inserted = last.get("inserted") if isinstance(last.get("inserted"), list) else []
        step_title = str(last.get("step_title") or "当前步骤").strip()
        if action == "inserted" and inserted:
            repair_text = f"在「{step_title}」前插入 " + "、".join(str(x) for x in inserted[:4])
        elif action == "retry":
            repair_text = f"重试「{step_title}」（{note or '同类失败'}）"
        elif action == "paused":
            repair_text = note or "补做耗尽，已暂停"
        else:
            repair_text = note or action or "暂无"
        step_text += f"；最近补做：{repair_text}"
    return goal_text, plan_text, step_text


def _render_doing(mgr: Any, task_data: Any, now: float, goals: Any = None, config: Any = None) -> str:
    lines = ["【正在做的事】"]
    goal_text, plan_text, step_text = _goal_summary(goals, config)
    rows = _task_rows(mgr)
    if rows is None:
        lines.extend([
            "- 当前任务：未知（读不到任务表）",
            "- 进度：未知",
            "- 是否被抢占：未知",
            "- 停下原因和缺口：未知",
            f"- 当前目标：{goal_text}",
            f"- 当前计划：{plan_text}",
            f"- 当前步骤：{step_text}",
        ])
        return "\n".join(lines)
    task: dict[str, Any] | None = None
    if mgr is not None:
        try:
            task = mgr.active_task("user") or mgr.active_task("autonomous")
        except Exception:  # noqa: BLE001
            try:
                task = mgr.active_task()
            except Exception:  # noqa: BLE001
                task = None
    if task is None:
        latest = rows[-1] if rows else None
        if latest is not None and str(latest.get("status") or "") == "paused":
            updated = latest.get("updated_at")
            if not isinstance(updated, (int, float)) or now - float(updated) <= STALE_PAUSED_SECONDS:
                run = _find_run(task_data, str(latest.get("run_id") or ""))
                detail = blocked_summary(
                    run.get("result_data") if isinstance(run, dict) else None,
                    latest.get("reason") or "blocked",
                    config,
                )
                current = f"暂无（上一件事：{_task_label(latest)}停下了：{detail}）"
                progress = (
                    _progress_text(run.get("progress")) if isinstance(run, dict) else ""
                ) or "暂无"
                stop_reason = detail
            else:
                current, progress, stop_reason = "暂无（现在没在做事）", "暂无", "暂无"
        else:
            current, progress, stop_reason = "暂无（现在没在做事）", "暂无", "暂无"
        lines.extend([
            f"- 当前任务：{current}",
            f"- 进度：{progress}",
            "- 是否被抢占：否",
            f"- 停下原因和缺口：{stop_reason}",
            f"- 当前目标：{goal_text}",
            f"- 当前计划：{plan_text}",
            f"- 当前步骤：{step_text}",
        ])
        return "\n".join(lines)

    label = _task_label(task)
    status_raw = str(task.get("status") or "")
    run_id = str(task.get("run_id") or "")
    run = _find_run(task_data, run_id)
    run_state = str(run.get("state") or "") if isinstance(run, dict) else ""
    run_status_field = str(task.get("run_status") or "")
    preempted = "否"
    stop_reason = "暂无"
    progress = "暂无"
    if run_state == "finished" and isinstance(run, dict):
        result = str(run.get("result_status") or "")
        reason = str(run.get("result_reason") or run.get("cancelled") or task.get("reason") or "")
        if result == "blocked":
            detail = blocked_summary(run.get("result_data"), reason or "blocked", config)
            current = f"{label}（停下了：{detail}）"
            stop_reason = detail
        elif result == "succeeded":
            current = f"{label}（刚做完）"
        else:
            detail = translate_reason(reason, config, strict=True)
            current = f"{label}（{_safe_status_label(result)}：{detail}）"
            stop_reason = detail
        progress = _progress_text(run.get("progress")) or "暂无"
    elif run_state == "suspended" or run_status_field == "suspended":
        preempted = "是（被更高优先级的动作打断，稍后会自动接着做）"
        current = f"{label}（被抢占暂停）"
        stop_reason = "被抢占（稍后会自动恢复）"
        progress = (
            _progress_text(run.get("progress")) if isinstance(run, dict) else ""
        ) or "暂无"
    elif status_raw == "paused":
        detail = blocked_summary(
            run.get("result_data") if isinstance(run, dict) else None,
            task.get("reason") or "blocked",
            config,
        )
        current = f"{label}（停下了）"
        stop_reason = detail
        progress = (
            _progress_text(run.get("progress")) if isinstance(run, dict) else ""
        ) or "暂无"
    else:
        current = f"{label}（{_safe_status_label(status_raw)}）"
        if run_id and not isinstance(run, dict):
            progress = "未知"
        else:
            progress = (
                _progress_text(run.get("progress")) if isinstance(run, dict) else ""
            ) or "暂无"
    lines.extend([
        f"- 当前任务：{current}",
        f"- 进度：{progress}",
        f"- 是否被抢占：{preempted}",
        f"- 停下原因和缺口：{stop_reason}",
        f"- 当前目标：{goal_text}",
        f"- 当前计划：{plan_text}",
        f"- 当前步骤：{step_text}",
    ])
    return "\n".join(lines)


def _render_activity(activity: Any) -> str:
    lines = ["【最近动态（最近游戏里发生的事（你没在对话时））】"]
    body = str(activity or "").strip()
    if body:
        for line in body.splitlines():
            text = line.strip()
            if text:
                lines.append(f"- {text}")
    else:
        lines.append("- 暂无")
    return "\n".join(lines)


def _tried_methods(run: Any) -> str:
    if not isinstance(run, dict):
        return "暂无"
    parts: list[str] = []
    attempts = _as_int(run.get("attempts"))
    preempted = _as_int(run.get("preempted"))
    if attempts > 0:
        parts.append(f"已经试过 {attempts} 次")
    if preempted > 0:
        parts.append(f"被打断后恢复过 {preempted} 次")
    return "；".join(parts) if parts else "暂无"


def _render_failure(mgr: Any, task_data: Any, config: Any = None) -> str:
    lines = ["【最近失败】"]
    rows = _task_rows(mgr)
    if rows is None:
        lines.append("- 原因：未知（读不到任务表）")
        lines.append("- 已试过的办法：未知")
        return "\n".join(lines)
    candidates: list[tuple[float, int, dict[str, Any]]] = []
    for index, row in enumerate(rows):
        status = str(row.get("status") or "")
        run_status = str(row.get("run_status") or "")
        failed = (
            status in ("failed", "rejected", "missing_skill")
            or (status == "paused" and run_status in ("blocked", "preempted"))
            or run_status in ("failed", "blocked", "preempted")
        )
        if failed:
            candidates.append((_as_float(row.get("updated_at")), index, row))
    if not candidates:
        lines.append("- 原因：暂无")
        lines.append("- 已试过的办法：暂无")
        return "\n".join(lines)
    _, _, row = max(candidates, key=lambda item: (item[0], item[1]))
    label = _task_label(row)
    run = _find_run(task_data, str(row.get("run_id") or ""))
    status = str(row.get("status") or "")
    run_status = str(row.get("run_status") or "")
    reason_raw = str(
        row.get("reason")
        or (run.get("result_reason") if isinstance(run, dict) else "")
        or (run.get("cancelled") if isinstance(run, dict) else "")
        or run_status
        or ""
    )
    if (
        (isinstance(run, dict) and str(run.get("result_status") or "") == "blocked")
        or run_status == "blocked"
        or status == "paused"
    ):
        detail = blocked_summary(
            run.get("result_data") if isinstance(run, dict) else None,
            reason_raw or "blocked",
            config,
        )
        cause = f"{label}停下了：{detail}"
    else:
        cause = f"{label}没做成：{translate_reason(reason_raw, config, strict=True)}"
    lines.append(f"- 原因：{cause}")
    lines.append(f"- 已试过的办法：{_tried_methods(run)}")
    return "\n".join(lines)


async def collect_snapshot(
    *,
    skills: Any = None,
    tasks: Any = None,
    goals: Any = None,
    activity: Any = "",
    status: Any = None,
    status_loaded: bool = False,
    places: Any = None,
    places_loaded: bool = False,
    config: Any = None,
    now: float | None = None,
) -> str:
    """收集真实状态并拼成一份统一接地快照（只读、短超时、失败不影响主流程）。"""

    if not status_loaded:
        status = await _fetch_status(skills)
    connected = isinstance(status, dict) and connection_state(status) == "connected"
    if config is None:
        config = getattr(skills, "config", None)
    mgr = tasks if tasks is not None else getattr(skills, "tasks", None)
    stamp = time.time() if now is None else float(now)

    async def _none() -> None:
        return None

    inventory, observed, places_value, ledger_value, task_data = await asyncio.gather(
        _fetch_inventory(skills) if connected else _none(),
        _fetch_observe(skills) if connected else _none(),
        _fetch_places(skills, places, places_loaded),
        _fetch_ledger(skills),
        _fetch_task_status(skills),
    )
    sections = [
        _render_self(status),
        _render_inventory(inventory, connected),
        _render_surroundings(observed, connected, places_value, config),
        _render_storage_ledger(ledger_value),
        _render_doing(mgr, task_data, stamp, goals, config),
        _render_activity(activity),
        _render_failure(mgr, task_data, config),
    ]
    return "\n".join([SNAPSHOT_HEADER, *sections])
