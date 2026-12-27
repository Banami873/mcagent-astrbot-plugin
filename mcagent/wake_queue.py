"""待唤醒队列：落库、重试、过期丢弃、合并发布与审计（自 main.py 拆出，行为不变）。"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from typing import Any

from astrbot.core.platform.message_type import MessageType

from . import mc_platform
from .activity import ActivityLog
from .bridge import sanitize_text
from .config import MC_PLATFORM_ID
from .mc_chat_flow import _begin_turn, _end_turn, _turn_active
from .player_client import connection_state
from .wakes import WAKE_GIVE_UP_SECONDS, WAKE_RETRY_SECONDS, WakeStore

logger = logging.getLogger(__name__)

# 会话正忙时排队的唤醒事件上限；空闲后合并成一条发出。
PENDING_WAKE_LIMIT = 8


def _activity_of(plugin: Any) -> ActivityLog:
    """Return the plugin's activity log, lazily creating it for lightweight test doubles."""

    log = getattr(plugin, "_activity", None)
    if not isinstance(log, ActivityLog):
        log = ActivityLog()
        try:
            plugin._activity = log
        except Exception:  # noqa: BLE001
            pass
    return log


def _audit_wake(
    plugin: Any,
    *,
    source: str,
    published: bool,
    queued: bool = False,
    merged: bool = False,
    task: dict[str, Any] | None = None,
    reason: str = "",
    kind: str = "",
    attempts: int | None = None,
) -> None:
    audit = getattr(plugin, "audit", None)
    if audit is None:
        return
    if not kind:
        kind = "mc_chat.death_wake" if source == "death" else "mc_chat.event_wake"
    record: dict[str, Any] = {
        "kind": kind,
        "source": source,
        "published": bool(published),
        "queued": bool(queued),
        "merged": bool(merged),
    }
    if isinstance(task, dict) and task:
        record["task"] = sanitize_text(str(task.get("task_name") or task.get("goal") or ""), 64)
        record["status"] = str(task.get("status") or "")
    if reason:
        record["reason"] = reason
    if attempts is not None:
        record["attempts"] = int(attempts)
    try:
        audit.write(record)
    except Exception:  # noqa: BLE001
        pass


async def _mc_wake_unavailable_reason(plugin: Any) -> str:
    """Check whether an MC system-event wake can be published right now."""

    cfg = getattr(plugin, "cfg", None)
    skills = getattr(plugin, "skills", None)
    if cfg is None or skills is None:
        return "unavailable"
    if MC_PLATFORM_ID not in cfg.adapters.llm:
        return "not_in_llm"
    if mc_platform.current_mc_platform() is None:
        return "platform_missing"
    try:
        status = await skills.probe_status(timeout=1.0)
    except Exception:  # noqa: BLE001
        status = None
    state = connection_state(status) if isinstance(status, dict) else "unknown"
    if state != "connected":
        return f"character_{state}"
    return ""


async def _publish_mc_wake_event(plugin: Any, text: str) -> bool:
    session = getattr(getattr(plugin, "link", None), "session", None)
    server_key = str(getattr(session, "node_id", "") or "").strip()
    server_name = str(getattr(session, "server_name", "") or "").strip() or server_key
    _begin_turn(plugin)
    published = False
    try:
        published = bool(
            mc_platform.publish_mc_event(
                server_id=server_key, server_name=server_name, text=text
            )
        )
    except Exception:  # noqa: BLE001
        published = False
    if not published:
        _end_turn(plugin)
    return published


def _wake_session(plugin: Any) -> str:
    """待发唤醒所属的 MC 公屏会话标识（只记录会话，不绑定游戏实例）。"""

    session = getattr(getattr(plugin, "link", None), "session", None)
    node_id = str(getattr(session, "node_id", "") or "").strip()
    sid = mc_platform.session_id_for_server(node_id) if node_id else ""
    if not sid:
        return MC_PLATFORM_ID
    return f"{MC_PLATFORM_ID}:{MessageType.GROUP_MESSAGE.value}:{sid}"


def _wake_store(plugin: Any) -> WakeStore | None:
    store = getattr(plugin, "_wake_store", None)
    if isinstance(store, WakeStore):
        return store
    state = getattr(plugin, "state", None)
    if state is None or not hasattr(state, "query") or not hasattr(state, "transaction"):
        return None
    try:
        store = WakeStore(state)
        plugin._wake_store = store
    except Exception:  # noqa: BLE001
        return None
    return store


def _sync_wake_mirror(plugin: Any, items: list[dict[str, Any]]) -> None:
    try:
        plugin._pending_wake_events = list(items)
    except Exception:  # noqa: BLE001
        pass


def _pending_wake_queue(plugin: Any) -> list[dict[str, Any]]:
    queue = getattr(plugin, "_pending_wake_events", None)
    if not isinstance(queue, list):
        queue = []
        try:
            plugin._pending_wake_events = queue
        except Exception:  # noqa: BLE001
            pass
    return queue


def _normalize_wake_record(plugin: Any, record: dict[str, Any]) -> dict[str, Any]:
    item = dict(record or {})
    item.setdefault("session", _wake_session(plugin))
    item.setdefault("source", "task")
    item.setdefault("text", "")
    item.setdefault("fallback", "")
    item.setdefault("task", None)
    item.setdefault("created_at", time.time())
    item.setdefault("attempts", 0)
    item.setdefault("retry_at", 0.0)
    item.setdefault("last_error", "")
    return item


def _load_pending_wakes(plugin: Any) -> list[dict[str, Any]]:
    store = _wake_store(plugin)
    if store is not None:
        try:
            items = store.pending()
        except Exception:  # noqa: BLE001
            items = list(_pending_wake_queue(plugin))
        else:
            _sync_wake_mirror(plugin, items)
        return list(items)
    return list(_pending_wake_queue(plugin))


def _has_pending_wakes(plugin: Any) -> bool:
    store = _wake_store(plugin)
    if store is not None:
        try:
            return bool(store.pending())
        except Exception:  # noqa: BLE001
            return bool(_pending_wake_queue(plugin))
    return bool(_pending_wake_queue(plugin))


def _enqueue_pending_wake(plugin: Any, record: dict[str, Any]) -> None:
    item = _normalize_wake_record(plugin, record)
    store = _wake_store(plugin)
    if store is not None:
        try:
            store.add(item, limit=PENDING_WAKE_LIMIT)
            _sync_wake_mirror(plugin, store.pending())
            return
        except Exception:  # noqa: BLE001
            logger.exception("[mcagent] 待发唤醒写入状态库失败，退回内存队列")
    queue = _pending_wake_queue(plugin)
    queue.append(item)
    while len(queue) > PENDING_WAKE_LIMIT:
        queue.pop(0)


def _remove_wake_batch(plugin: Any, batch: list[dict[str, Any]]) -> None:
    """发送前先把批次从待发视图取出，发送期间新到的唤醒不会被合并进去。"""

    store = _wake_store(plugin)
    if store is not None:
        batch_ids = {int(r["id"]) for r in batch if isinstance(r.get("id"), int)}
        try:
            remaining = [r for r in store.pending() if int(r.get("id", 0)) not in batch_ids]
        except Exception:  # noqa: BLE001
            remaining = []
        _sync_wake_mirror(plugin, remaining)
        return
    queue = _pending_wake_queue(plugin)
    drop_ids = {id(r) for r in batch}
    queue[:] = [r for r in queue if id(r) not in drop_ids]


def _drop_wakes(plugin: Any, batch: list[dict[str, Any]]) -> None:
    store = _wake_store(plugin)
    if store is not None:
        ids = [int(r["id"]) for r in batch if isinstance(r.get("id"), int)]
        try:
            store.drop(ids)
            _sync_wake_mirror(plugin, store.pending())
        except Exception:  # noqa: BLE001
            logger.exception("[mcagent] 删除已送达唤醒失败")
        return
    queue = _pending_wake_queue(plugin)
    drop_ids = {id(r) for r in batch}
    queue[:] = [r for r in queue if id(r) not in drop_ids]


def _audit_wake_dropped(plugin: Any, item: dict[str, Any], *, reason: str, attempts: int) -> None:
    _audit_wake(
        plugin,
        source=str(item.get("source") or "task"),
        published=False,
        task=item.get("task") if isinstance(item.get("task"), dict) else None,
        reason=reason,
        kind="mc_chat.wake_dropped",
        attempts=attempts,
    )


def _expire_pending_wakes(plugin: Any, now: float | None = None) -> int:
    """丢弃超过一天仍无法投递的唤醒并记审计；返回丢弃条数。"""

    stamp = time.time() if now is None else float(now)
    items = _load_pending_wakes(plugin)
    expired = [
        item
        for item in items
        if stamp - float(item.get("created_at") or stamp) >= WAKE_GIVE_UP_SECONDS
    ]
    if not expired:
        return 0
    for item in expired:
        _audit_wake_dropped(
            plugin,
            item,
            reason="undeliverable_for_a_day",
            attempts=int(item.get("attempts") or 0) + 1,
        )
    _drop_wakes(plugin, expired)
    return len(expired)


def _mark_wake_failure(plugin: Any, batch: list[dict[str, Any]], *, now: float, reason: str) -> None:
    expired = [
        item
        for item in batch
        if now - float(item.get("created_at") or now) >= WAKE_GIVE_UP_SECONDS
    ]
    retry: list[dict[str, Any]] = []
    for item in batch:
        if item not in expired:
            retry.append(item)
    if expired:
        for item in expired:
            _audit_wake_dropped(
                plugin,
                item,
                reason="undeliverable_for_a_day",
                attempts=int(item.get("attempts") or 0) + 1,
            )
        _drop_wakes(plugin, expired)
    if not retry:
        return
    retry_at = now + WAKE_RETRY_SECONDS
    store = _wake_store(plugin)
    if store is not None:
        ids = [int(r["id"]) for r in retry if isinstance(r.get("id"), int)]
        try:
            store.fail(ids, retry_at=retry_at, error=reason)
            _sync_wake_mirror(plugin, store.pending())
        except Exception:  # noqa: BLE001
            logger.exception("[mcagent] 记录唤醒重试失败")
        return
    queue = _pending_wake_queue(plugin)
    for item in retry:
        item["attempts"] = int(item.get("attempts") or 0) + 1
        item["retry_at"] = retry_at
        item["last_error"] = str(reason or "")[:200]
        queue.append(item)


async def _deliver_task_fallback(plugin: Any, text: str) -> bool:
    body = str(text or "").strip()
    if not body:
        return False
    publisher = getattr(plugin, "_publish_task_notification_mc", None)
    if callable(publisher):
        try:
            result = publisher(text=body)
            if inspect.isawaitable(result):
                result = await result
            return bool(result)
        except Exception:  # noqa: BLE001
            return False
    skills = getattr(plugin, "skills", None)
    say = getattr(skills, "say", None)
    if not callable(say):
        return False
    try:
        result = say(body)
        if inspect.isawaitable(result):
            result = await result
        return str(result).startswith("已在游戏内发言")
    except Exception:  # noqa: BLE001
        return False


async def _publish_merged_wake(plugin: Any, batch: list[dict[str, Any]]) -> tuple[bool, str]:
    lines = [
        str(item.get("text") or "").strip()
        for item in batch
        if isinstance(item, dict) and str(item.get("text") or "").strip()
    ]
    if not lines:
        return True, ""
    merged_text = "\n".join(lines)
    reason = await _mc_wake_unavailable_reason(plugin)
    published = False
    if not reason:
        published = await _publish_mc_wake_event(plugin, merged_text)
    if published:
        for item in batch:
            if not isinstance(item, dict):
                continue
            _audit_wake(
                plugin,
                source=str(item.get("source") or "task"),
                published=True,
                merged=True,
                task=item.get("task"),
            )
        return True, ""
    failure_reason = reason or "publish_failed"
    for item in batch:
        if not isinstance(item, dict):
            continue
        if int(item.get("attempts") or 0) > 0:
            continue  # 首次失败已回退并记审计，重试失败不再重复回退
        source = str(item.get("source") or "task")
        if source == "task":
            task = item.get("task") if isinstance(item.get("task"), dict) else {}
            fallback = str(item.get("fallback") or "").strip() or str(item.get("text") or "").strip()
            await _deliver_task_fallback(plugin, fallback)
            _audit_wake(
                plugin,
                source="task",
                published=False,
                merged=True,
                task=task,
                reason=failure_reason,
            )
        else:
            text = str(item.get("text") or "").strip()
            if text:
                _activity_of(plugin).add(text)
            _audit_wake(
                plugin,
                source=source,
                published=False,
                merged=True,
                reason=failure_reason,
            )
    return False, failure_reason


async def _flush_pending_wakes(plugin: Any) -> None:
    if getattr(plugin, "_wake_flush_running", False):
        return
    try:
        plugin._wake_flush_running = True
    except Exception:  # noqa: BLE001
        pass
    try:
        while True:
            if _turn_active(plugin):
                return
            _expire_pending_wakes(plugin)
            items = _load_pending_wakes(plugin)
            if not items:
                return
            now = time.time()
            by_session: dict[str, list[dict[str, Any]]] = {}
            for item in items:
                by_session.setdefault(str(item.get("session") or ""), []).append(item)
            progressed = False
            for group in by_session.values():
                due = [r for r in group if float(r.get("retry_at") or 0.0) <= now]
                if not due:
                    continue
                _remove_wake_batch(plugin, due)
                ok, reason = await _publish_merged_wake(plugin, due)
                if ok:
                    _drop_wakes(plugin, due)
                else:
                    _mark_wake_failure(plugin, due, now=time.time(), reason=reason)
                progressed = True
                break
            if not progressed:
                return
    finally:
        try:
            plugin._wake_flush_running = False
        except Exception:  # noqa: BLE001
            pass


def _maybe_schedule_wake_flush(plugin: Any) -> None:
    if getattr(plugin, "_wake_flush_running", False):
        return
    if not _has_pending_wakes(plugin):
        return
    link = getattr(plugin, "link", None)
    if link is not None:
        try:
            if not link.is_connected():
                return
        except Exception:  # noqa: BLE001
            return
    items = _load_pending_wakes(plugin)
    now = time.time()
    if not any(float(item.get("retry_at") or 0.0) <= now for item in items):
        return
    task = getattr(plugin, "_wake_flush_task", None)
    if task is not None and not task.done():
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    spawn = getattr(plugin, "_spawn", None)
    try:
        if callable(spawn):
            new_task = spawn(_flush_pending_wakes(plugin))
        else:
            new_task = asyncio.create_task(_flush_pending_wakes(plugin))
    except RuntimeError:
        return
    try:
        plugin._wake_flush_task = new_task
    except Exception:  # noqa: BLE001
        pass
