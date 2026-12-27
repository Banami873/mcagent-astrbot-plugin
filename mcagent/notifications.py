"""任务结束通知：固定模板生成与按发起处发送（TASK-NOTIFICATIONS.md）。"""

from __future__ import annotations

import inspect
import logging
from typing import Any, Callable

from .labels import task_label, tool_label
from .player_client import connection_state

_log = logging.getLogger(__name__)

_REASON_LABELS = {
    "missing_materials": "缺少材料",
    "option_not_applicable": "当前方案不适用",
    "invalid_option": "方案无效",
    "region_not_authorized": "区域未授权",
    "place_not_authorized": "地点未授权",
    "region_too_small": "区域太小",
    "region_too_large": "区域太大",
    "out_of_scope": "目标超出授权范围",
    "terrain_uneven": "地面不平",
    "unsafe_geometry": "结构不安全",
    "blueprint_invalid": "图纸无效",
    "blueprint_too_large": "图纸过大",
    "blueprint_conflict": "图纸冲突",
    "site_not_clear": "场地未清空",
    "world_changed": "已建部分发生变化",
    "invalid_support": "缺少放置依托",
    "placement_failed": "放置未完成",
    "plan_not_found": "找不到勘测计划",
    "plan_invalid": "勘测计划无效",
    "plan_mismatch": "勘测条件已变化",
    "world_not_observed": "世界状态未观察到",
    "not_at_target": "没有到达目标位置",
    "station_required": "需要工作台",
    "station_not_found": "找不到工作台",
    "no_suitable_position": "找不到合适位置",
    "inventory_full": "背包已满",
    "item_not_found": "缺少物品",
    "wrong_item": "物品不对",
    "no_tool": "缺少工具",
    "no_path": "没有可行路径",
    "move_timeout": "移动超时",
    "move_failed": "移动失败",
    "timeout": "执行超时",
    "stuck": "卡住了",
    "stopped": "被中断",
    "died": "角色死亡",
    "dead": "角色死亡",
    "disconnected": "角色断线",
    "preempted": "被抢占",
    "blocked": "条件不满足",
    "failed": "执行失败",
    "unknown": "未知原因",
    "unknown_error": "未知错误",
    "verification_failed": "结果核对未通过",
    "collect_unconfirmed": "拾取未确认",
    "no_targets": "没有可操作目标",
    "target_not_found": "找不到目标",
    "out_of_range": "目标超出范围",
    "protected_block": "目标方块受保护",
    "invalid_state": "当前状态不允许",
    "no_logs": "缺少原木",
    "not_enough_logs": "原木不足",
    "no_supplement": "缺少补充材料",
    "no_support_for_fill": "缺少支撑",
    "no_work_pose": "找不到工作位置",
    "water_above_plane": "水面上方无法施工",
    "water_inflow": "有水流入",
    "sponge_not_collected": "湿海绵未收集",
    "unload_insufficient": "卸载点容量不足",
    "no_authorized_unload": "没有可用卸载点",
    "player_not_found": "找不到玩家",
    "interrupted": "被中断",
    "invalid_params": "参数无效",
    "busy": "角色正忙",
    "block_not_allowed": "这种方块不允许操作",
    "capability_unavailable": "该能力当前不可用",
    "food_full": "现在不饿",
    "no_held_item": "主手没有拿物品",
    "no_open_window": "没有打开的容器窗口",
    "not_connected": "角色未连接",
    "not_food": "这不是食物",
    "not_found": "找不到目标",
    "not_interactable": "这个方块不能交互",
    "target_occupied": "目标位置被占用",
    "unsupported_target": "不支持这种目标",
}


def translate_reason(reason: Any) -> str:
    text = str(reason or "").strip()
    if not text:
        return "执行失败"
    key = text.lower()
    if key in _REASON_LABELS:
        return _REASON_LABELS[key]
    if key.startswith("move_"):
        tail = key[5:]
        return f"移动失败（{_REASON_LABELS.get(tail, tail)}）"
    if any("\u4e00" <= ch <= "\u9fff" for ch in text):
        return text
    return "执行失败"


def shorten_text(value: Any, limit: int = 60) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)] + "…"


def blocked_summary(result_data: Any, reason: Any = "") -> str:
    data = result_data if isinstance(result_data, dict) else {}
    candidates: list[str] = []
    if data.get("required"):
        candidates.append(f"需要{tool_label(data.get('required'))}")
    material = data.get("material_request") if isinstance(data.get("material_request"), dict) else None
    if material:
        items = material.get("items")
        if isinstance(items, list) and items:
            parts = []
            for item in items[:3]:
                if isinstance(item, dict) and item.get("item"):
                    parts.append(f"{item.get('item')} {item.get('shortfall', 0)}")
            if parts:
                candidates.append("缺 " + "、".join(parts))
        for key in ("summary", "quote_text"):
            value = material.get(key)
            if isinstance(value, str) and value.strip():
                candidates.append(value.strip().splitlines()[0])
    for key in ("summary", "quote_text"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            candidates.append(value.strip().splitlines()[0])
    missing = data.get("missing")
    if isinstance(missing, list) and missing:
        parts = []
        for item in missing:
            if isinstance(item, dict) and item.get("item"):
                parts.append(f"{item.get('item')} {item.get('shortfall', 0)}")
        if parts:
            candidates.append("缺 " + "、".join(parts))
    if not candidates:
        for key in ("detail", "note", "recommended", "closest"):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                candidates.append(value.strip())
                break
    if candidates:
        return shorten_text(candidates[0])
    return translate_reason(reason or "blocked")


def format_notification(task: dict[str, Any], detail: str = "") -> str | None:
    status = str(task.get("status") or "")
    run_status = str(task.get("run_status") or "")
    label = task_label(task.get("task_name") or task.get("goal"))
    if status == "completed":
        return f"{label}做完了"
    if status == "failed":
        return f"{label}没做成：{translate_reason(task.get('reason'))}"
    if status == "paused" and run_status == "blocked":
        summary = shorten_text(detail) if str(detail or "").strip() else translate_reason(task.get("reason") or "blocked")
        return f"{label}停下了：{summary}"
    return None


def format_event_text(task: dict[str, Any], detail: str = "") -> str | None:
    """事件唤醒时喂给模型的系统事件句（不是玩家发言，也不带任务号）。"""

    status = str(task.get("status") or "")
    run_status = str(task.get("run_status") or "")
    label = task_label(task.get("task_name") or task.get("goal"))
    if status == "completed":
        return f"你刚才做的{label}做完了。"
    if status == "failed":
        return f"你刚才做的{label}没做成：{translate_reason(task.get('reason'))}。"
    if status == "paused" and run_status == "blocked":
        summary = shorten_text(detail) if str(detail or "").strip() else translate_reason(task.get("reason") or "blocked")
        return f"你刚才做的{label}停下了：{summary}。"
    return None


def character_name_from_status(status: Any) -> str:
    if not isinstance(status, dict):
        return ""
    for key in ("username", "name"):
        value = status.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    me = status.get("self")
    if isinstance(me, dict):
        for key in ("name", "username"):
            value = me.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def _default_publish_mc(**kwargs: Any) -> bool:
    from . import mc_platform

    return bool(mc_platform.publish_mc_chat(**kwargs))


class TaskNotifier:
    """轮询任务终态并路由通知；每个任务只尝试发送一次。"""

    def __init__(
        self,
        tasks: Any,
        *,
        config: Any,
        skills: Any = None,
        identity: Any = None,
        link: Any = None,
        send_qq: Callable[[str, str], Any] | None = None,
        publish_mc: Callable[..., Any] | None = None,
        wake_mc: Callable[[dict[str, Any], str], Any] | None = None,
        audit: Any = None,
        logger: Any = None,
    ):
        self.tasks = tasks
        self.config = config
        self.skills = skills
        self.identity = identity
        self.link = link
        self._send_qq = send_qq
        self._publish_mc = publish_mc or _default_publish_mc
        self._wake_mc = wake_mc
        self.audit = audit
        self._logger = logger or _log

    async def poll_once(self) -> list[str]:
        if self.tasks is None or self.skills is None:
            return []
        runs = await self.skills.poll_task_runs()
        if runs is None:
            return []
        sent: list[str] = []
        for task in self.tasks.unnotified_final_tasks():
            tid = str(task.get("task_id") or "")
            if not tid:
                continue
            run = runs.get(str(task.get("run_id") or "")) if isinstance(runs, dict) else None
            detail = str(task.get("notify_detail") or "")
            if isinstance(run, dict) and run.get("result_data"):
                detail = blocked_summary(run.get("result_data"), run.get("result_reason") or run.get("cancelled") or task.get("reason"))
            text = format_notification(task, detail)
            if not text:
                continue
            if not self.tasks.mark_notified(tid):
                continue
            event_text = format_event_text(task, detail) or text
            delivered = await self._deliver(task, text, event_text)
            if delivered:
                sent.append(tid)
                self._write_audit({
                    "kind": "task.notify.sent",
                    "task_id": tid,
                    "origin": task.get("origin_kind"),
                    "status": task.get("status"),
                    "run_status": task.get("run_status"),
                })
        return sent

    async def _deliver(self, task: dict[str, Any], text: str, event_text: str = "") -> bool:
        kind = str(task.get("origin_kind") or "")
        ref = str(task.get("origin_ref") or "")
        if kind == "qq":
            if not ref:
                self._failed(task, "qq", "missing_origin")
                return False
            ok = await self._send_qq_message(ref, text)
            if not ok:
                self._failed(task, "qq", "send_failed")
            return ok
        if kind == "mc":
            if self._wake_mc is not None:
                woke = False
                try:
                    woke = self._wake_mc(task, event_text or text)
                    if inspect.isawaitable(woke):
                        woke = await woke
                except Exception:  # noqa: BLE001
                    woke = False
                if woke:
                    return True
            return await self._deliver_mc(task, text)
        if kind == "mc_event":
            return await self._deliver_mc(task, text)
        if kind == "autonomous":
            delivered = await self._deliver_mc(task, text)
            if self._speak_qq():
                umo = self._owner_umo()
                if not umo:
                    self._failed(task, "qq", "owner_identity_missing")
                else:
                    ok = await self._send_qq_message(umo, text)
                    if not ok:
                        self._failed(task, "qq", "send_failed")
                    delivered = ok or delivered
            return delivered
        self._failed(task, kind or "unknown", "unknown_origin")
        return False

    async def _deliver_mc(self, task: dict[str, Any], text: str) -> bool:
        if self.skills is None:
            self._failed(task, "mc", "skills_unavailable")
            return False
        try:
            status = await self.skills.probe_status(timeout=1.0)
        except Exception:  # noqa: BLE001
            status = None
        if not isinstance(status, dict) or connection_state(status) != "connected":
            self._skipped(task, "mc", "character_offline")
            return False
        player = character_name_from_status(status)
        if not player:
            self._failed(task, "mc", "character_name_missing")
            return False
        session = getattr(self.link, "session", None) if self.link is not None else None
        server_key = str(getattr(session, "node_id", "") or "").strip()
        server_name = str(getattr(session, "server_name", "") or "").strip() or server_key
        try:
            published = self._publish_mc(
                server_id=server_key, server_name=server_name, player=player, text=text
            )
            if inspect.isawaitable(published):
                published = await published
            published = bool(published)
        except Exception:  # noqa: BLE001
            published = False
        if not published:
            self._failed(task, "mc", "publish_failed")
            return False
        return True

    async def _send_qq_message(self, umo: str, text: str) -> bool:
        if self._send_qq is None:
            return False
        try:
            result = self._send_qq(umo, text)
            if inspect.isawaitable(result):
                result = await result
            return bool(result)
        except Exception:  # noqa: BLE001
            return False

    def _speak_qq(self) -> bool:
        return bool(getattr(getattr(self.config, "autonomy", None), "speak_qq", False))

    def _owner_umo(self) -> str:
        owner = str(getattr(self.config, "owner_name", "") or "").strip()
        if not owner:
            return ""
        identity = self.identity
        if identity is not None and callable(getattr(identity, "ops_identity", None)):
            try:
                found = identity.ops_identity(owner)
            except Exception:  # noqa: BLE001
                found = None
            if isinstance(found, (tuple, list)) and len(found) == 2 and found[0] and found[1]:
                return f"{found[0]}:FriendMessage:{found[1]}"
        for admin in getattr(self.config, "admins", ()) or ():
            if str(getattr(admin, "name", "") or "").strip() != owner:
                continue
            for ident in getattr(admin, "identities", ()) or ():
                if not isinstance(ident, dict):
                    continue
                adapter = str(ident.get("adapter_id") or "").strip()
                user = str(ident.get("user_id") or "").strip()
                if adapter and user:
                    return f"{adapter}:FriendMessage:{user}"
        return ""

    def _failed(self, task: dict[str, Any], channel: str, reason: str) -> None:
        record = {
            "kind": "task.notify.failed",
            "task_id": task.get("task_id"),
            "origin": task.get("origin_kind"),
            "channel": channel,
            "reason": reason,
        }
        self._logger.warning(
            f"[mcagent] 任务通知发送失败 task={record['task_id']} channel={channel} reason={reason}"
        )
        self._write_audit(record)

    def _skipped(self, task: dict[str, Any], channel: str, reason: str) -> None:
        self._logger.info(
            f"[mcagent] 任务通知跳过 task={task.get('task_id')} channel={channel} reason={reason}"
        )
        self._write_audit({
            "kind": "task.notify.skipped",
            "task_id": task.get("task_id"),
            "origin": task.get("origin_kind"),
            "channel": channel,
            "reason": reason,
        })

    def _write_audit(self, record: dict[str, Any]) -> None:
        if self.audit is None:
            return
        try:
            self.audit.write(record)
        except Exception:  # noqa: BLE001
            pass
