"""AstrBot plugin entry for MC Agent.

唤醒队列落库与重试、工具按场景隐藏参考并改写自 Cogito 插件
（https://github.com/Kitsunegami-HI/astrbot_plugin_cogito，提交 12c227c24270b98f2918f9151843e3ac57bf75d0，
MIT，Copyright (c) 2026 MagicFoxDemon）；只借鉴语义，不引入其 Link 协议、客户端模组与游戏实例绑定。

Responsibilities:
  * run the WebSocket link server that the Fabric mod connects to;
  * hard-intercept messages from ``adapters.ops`` before they can reach the LLM
    (high-priority custom filter + ``stop_event``), routing them only to
    deterministic handlers: approval-code replies, QQ<->MC bridge, read-only
    admin diagnostics;
  * expose LLM tools (``mc_status`` / ``mc_character`` / ``mc_place`` / ``mc_actions`` /
    ``mc_do`` / ``mc_observe`` / ``mc_task`` / ``mc_command_exec``)
    on ``adapters.llm``; non-admin requests and requests without character control
    have unavailable tools removed from ``req.func_tool`` before the model sees them;
  * entry methods only convert input/output; approval lifecycle is owned by
    ``mcagent.approval_flow`` and the policy pipeline.

Messages from adapters that are in neither list are ignored (fail-closed).

专注模式回合处理（临时专注块、静默侧消息、回复只作笔记、空转唤醒、主动发言工具）
语义改写自 astrbot_plugin_cogito（提交 12c227c24270b98f2918f9151843e3ac57bf75d0，
Copyright (c) 2026 MagicFoxDemon，MIT 许可）：保留我方回合流程、目标计划、预算与审计，
不引入 Link 协议、客户端模组、游戏实例绑定、SQLite 唤醒表与美元花费上限。
"""

import asyncio
import inspect
import json
import logging
import math
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

from astrbot.api.all import AstrBotConfig, Context, Star, logger, register
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.message_components import Plain
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.message_type import MessageType
from astrbot.core.star.filter.custom_filter import CustomFilter
from astrbot.core.star.star_tools import StarTools

from .mcagent.activity import (
    ActivityLog,
    chat_text,
    death_text,
    join_text,
    leave_text,
    self_death_text,
)
from .mcagent.approval import ApprovalManager
from .mcagent.approval_flow import ApprovalFlow
from .mcagent.audit import AuditLog
from .mcagent.autonomy import (
    ACTION_ABANDON,
    ACTION_DONE,
    ACTION_GO_PLACE,
    ACTION_SAY,
    ACTION_SILENT,
    ACTION_TASK,
    AUTONOMOUS_PRIORITY,
    SILENT_TOKEN,
    TRIGGER_IDLE,
    TRIGGER_TASK_FINISHED,
    AutonomyRunner,
    AutonomyState,
    ModelReply,
    TurnInputs,
    default_note_for,
)
from .mcagent.budget import BudgetManager
from .mcagent.bridge import Bridge, sanitize_text
from .mcagent.channels import DualApprovalChannel, MCPrivateApprovalChannel, QQPrivateApprovalChannel
from .mcagent.config import MC_PLATFORM_ID, Config, ConfigError, load_config
from .mcagent.context import build_llm_context, build_wake_note
from .mcagent.conversation import (
    KIND_MC_PUBLIC,
    KIND_QQ_GROUP,
    KIND_QQ_PRIVATE,
    ConversationEvent,
    ConversationService,
    apply_recall_policy,
)
from .mcagent import mc_platform
from .mcagent.identity import Actor, IdentityService
from .mcagent.hooks import (
    CompanionParticipationHook,
    LivingMemoryMemoryHook,
)
from .mcagent.ingress import (
    TrafficRouter,
    handle_qq_bind,
    in_designated_group,
    is_admin_command,
    mc_bind_reply,
    ops_group_route,
    ops_private_route,
)
from .mcagent.privacy import Audience, ConsentStore
from .mcagent.protocol import has_capability
from .mcagent.unified_id import load_unified_api
from .mcagent.queries import (
    format_player_for_llm,
    format_players_for_llm,
    format_position,
    format_status_for_llm,
)
from .mcagent.state import StateStore
from .mcagent.wakes import WAKE_GIVE_UP_SECONDS, WAKE_RETRY_SECONDS, WakeStore
from .mcagent.link.outbound import OutboundLink
from .mcagent.link.server import (
    LinkNotConnected,
    LinkRemoteError,
    LinkServer,
    LinkTimeout,
)
from .mcagent.pipeline import PolicyEngine
from .mcagent.snapshot import collect_snapshot
from .mcagent.player_client import connection_state, create_player_client
from .mcagent.notifications import (
    TaskNotifier,
    character_name_from_status,
    format_notification,
)
from .mcagent.rules import CommandPolicy
from .mcagent.skills import CharacterSkills
from .mcagent.goals import GoalManager
from .mcagent.focus import FocusManager, build_focus_block, limit_reminder
from .mcagent.tasks import TaskManager
from .mcagent.small_ai import CallableSmallAI, UnavailableSmallAI

PLUGIN_NAME = "astrbot_plugin_mcagent"
MC_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,16}$")
TOOL_OUTPUT_LIMIT = 2000
_OP_GROUP_SEND_TIMEOUT = 10.0
AUTONOMY_SOURCE_PREFIX = "mcagent_autonomy:"
AUTONOMY_TURN_TIMEOUT = 120.0
# 专注回合并发的侧消息（工具调用状态、统计、思考）不发给用户（同 Cogito QUIET_TYPES）。
FOCUS_QUIET_TYPES = frozenset({"tool_call", "tool_call_result", "agent_stats", "reasoning"})
FOCUS_TELL_COOLDOWN_SECONDS = 30.0
# 同一 MC 公屏会话的模型回合串行执行，避免 AstrBot 会话提交冲突。
MC_TURN_WAIT_TIMEOUT = 180.0
MC_TURN_STALE_SECONDS = 240.0
# on_agent_done 早于分段回复插件保存历史，兜底延迟释放会话锁，等整轮收尾。
MC_TURN_SETTLE_SECONDS = 5.0
# 插件先于平台管理器加载平台实例，启动初期的“平台实例缺失”告警先等宽限期结束。
PLATFORM_LOAD_GRACE_SECONDS = 120.0
# 会话正忙时排队的唤醒事件上限；空闲后合并成一条发出。
PENDING_WAKE_LIMIT = 8
GAP_HINT_TEXT = "和服务器之间的连接中断过，期间发生的事可能没看到"

# The custom filter runs in the waking stage, before the plugin instance is
# guaranteed to be reachable from the filter, so the active ops adapter ids live
# in a module-level set updated on every plugin __init__.
_OPS_ADAPTER_IDS: set[str] = set()
# Same reason as _OPS_ADAPTER_IDS: filters run in the waking stage before the
# plugin instance is reachable, so LLM adapter ids are also mirrored here.
_LLM_ADAPTER_IDS: set[str] = set()

_LINK_LOG_BRIDGE_NAME = "mcagent-link-bridge"


class _LinkLogBridge(logging.Handler):
    """Forward the framework-agnostic ``mcagent.link`` logger into AstrBot's logger.

    ``mcagent.link`` uses the stdlib logging module (so core modules stay
    importable without AstrBot); AstrBot only attaches its log sink to its own
    loggers, so without this bridge connect/disconnect/reconnect warnings never
    show up in ``astrbot.log``.
    """

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = f"[mcagent] {record.getMessage()}"
            if record.exc_info:
                message = f"{message}\n{logging.Formatter().formatException(record.exc_info)}"
            if record.levelno >= logging.ERROR:
                logger.error(message)
            elif record.levelno >= logging.WARNING:
                logger.warning(message)
            else:
                logger.info(message)
        except Exception:  # noqa: BLE001
            pass


def _install_link_log_bridge() -> None:
    link_logger = logging.getLogger("mcagent.link")
    if any(getattr(handler, "name", "") == _LINK_LOG_BRIDGE_NAME for handler in link_logger.handlers):
        return
    handler = _LinkLogBridge()
    handler.name = _LINK_LOG_BRIDGE_NAME
    handler.setLevel(logging.INFO)
    link_logger.addHandler(handler)
    link_logger.setLevel(logging.INFO)
    link_logger.propagate = False


class OpsTrafficFilter(CustomFilter):
    """Match every message whose platform instance id is in ``adapters.ops``."""

    def filter(self, event: AstrMessageEvent, cfg: AstrBotConfig) -> bool:
        try:
            adapter_id = event.get_platform_id()
        except Exception:  # noqa: BLE001
            return False
        return bool(adapter_id) and adapter_id in _OPS_ADAPTER_IDS


class CharacterWakeFilter(CustomFilter):
    """Match a waking message (private chat / @mentions / wake word) on an LLM adapter."""

    def filter(self, event: AstrMessageEvent, cfg: AstrBotConfig) -> bool:
        try:
            adapter_id = event.get_platform_id()
        except Exception:  # noqa: BLE001
            return False
        if not adapter_id or adapter_id not in _LLM_ADAPTER_IDS:
            return False
        return bool(getattr(event, "is_at_or_wake_command", False))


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


def _note_link_gap_activity(plugin: Any) -> None:
    """Record one gap hint when the link reconnected or the event sequence jumped."""

    link = getattr(plugin, "link", None)
    session = getattr(link, "session", None) if link is not None else None
    if session is None:
        return
    try:
        gaps = int(getattr(session, "event_gaps", 0) or 0)
    except (TypeError, ValueError):
        gaps = 0
    prev = getattr(plugin, "_activity_link_session", None)
    if prev is not session:
        reconnected = prev is not None
        try:
            plugin._activity_link_session = session
            plugin._activity_link_seen_gaps = gaps if reconnected else 0
        except Exception:  # noqa: BLE001
            pass
        if reconnected:
            _activity_of(plugin).add(GAP_HINT_TEXT)
            return
        if gaps <= 0:
            return
        _activity_of(plugin).add(GAP_HINT_TEXT)
        try:
            plugin._activity_link_seen_gaps = gaps
        except Exception:  # noqa: BLE001
            pass
        return
    try:
        seen = int(getattr(plugin, "_activity_link_seen_gaps", 0) or 0)
    except (TypeError, ValueError):
        seen = 0
    if gaps > seen:
        _activity_of(plugin).add(GAP_HINT_TEXT)
        try:
            plugin._activity_link_seen_gaps = gaps
        except Exception:  # noqa: BLE001
            pass


def _mc_chat_window_audit(
    plugin: Any, action: str, player: str, reason: str, remaining: float
) -> None:
    audit = getattr(plugin, "audit", None)
    if audit is None:
        return
    try:
        audit.write(
            {
                "kind": "mc_chat.window",
                "action": action,
                "reason": reason,
                "player": str(player or "")[:16],
                "remaining": round(max(0.0, float(remaining)), 1),
            }
        )
    except Exception:  # noqa: BLE001
        pass


def _mc_chat_window_close(plugin: Any, reason: str, now: float) -> None:
    player = str(getattr(plugin, "_mc_chat_window_player", "") or "")
    if not player:
        return
    try:
        until = float(getattr(plugin, "_mc_chat_window_until", 0.0) or 0.0)
    except (TypeError, ValueError):
        until = 0.0
    remaining = max(0.0, until - now)
    try:
        plugin._mc_chat_window_player = ""
        plugin._mc_chat_window_until = 0.0
    except Exception:  # noqa: BLE001
        pass
    _mc_chat_window_audit(plugin, "close", player, reason, remaining)


def _mc_chat_window_expire(plugin: Any, now: float | None = None) -> bool:
    now = time.monotonic() if now is None else float(now)
    player = str(getattr(plugin, "_mc_chat_window_player", "") or "")
    if not player:
        return False
    try:
        until = float(getattr(plugin, "_mc_chat_window_until", 0.0) or 0.0)
    except (TypeError, ValueError):
        return False
    if until <= 0 or now < until:
        return False
    _mc_chat_window_close(plugin, "timeout", now)
    return True


def _turn_active(plugin: Any) -> bool:
    fn = getattr(plugin, "_mc_turn_active", None)
    if callable(fn):
        return bool(fn())
    return bool(getattr(plugin, "_mc_turn_busy", False))


def _begin_turn(plugin: Any) -> None:
    fn = getattr(plugin, "_begin_mc_turn", None)
    if callable(fn):
        fn()


def _end_turn(plugin: Any) -> None:
    fn = getattr(plugin, "_end_mc_turn", None)
    if callable(fn):
        fn()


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


async def _wake_death_event(plugin: Any, message: str) -> bool:
    text = self_death_text(message)
    if not text:
        return False
    reason = await _mc_wake_unavailable_reason(plugin)
    if reason:
        _activity_of(plugin).add(text)
        _audit_wake(plugin, source="death", published=False, reason=reason)
        return False
    record = {"source": "death", "text": text, "fallback": text, "task": None}
    if _turn_active(plugin):
        _enqueue_pending_wake(plugin, record)
        _audit_wake(plugin, source="death", published=False, queued=True, reason="busy")
        return True
    published = await _publish_mc_wake_event(plugin, text)
    if not published:
        _activity_of(plugin).add(text)
        _enqueue_pending_wake(
            plugin,
            {
                **record,
                "attempts": 1,
                "retry_at": time.time() + WAKE_RETRY_SECONDS,
                "last_error": "publish_failed",
            },
        )
    _audit_wake(
        plugin,
        source="death",
        published=published,
        reason="" if published else "publish_failed",
    )
    return published


async def _handle_player_death_event(plugin: Any, data: dict) -> None:
    player = str(data.get("player_name", "") or "").strip()
    if not player:
        return
    message = str(data.get("message", "") or "").strip()
    if data.get("is_bot"):
        await _wake_death_event(plugin, message)
    else:
        _activity_of(plugin).add(death_text(player, message))


def _clean(text: Any, limit: int = TOOL_OUTPUT_LIMIT) -> str:
    if not isinstance(text, str):
        text = "" if text is None else str(text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(ch for ch in text if ch == "\n" or ch == "\t" or ord(ch) >= 32)
    text = text.replace("\x7f", "")
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


async def _lookup_player_detail(link: Any, name: str, timeout: float) -> dict[str, Any] | None:
    """Best-effort read-only player.get lookup; None when unavailable, offline or failed."""

    if link is None or not link.is_connected():
        return None
    try:
        result = await link.request("player.get", {"player": name}, timeout=timeout)
    except Exception:  # noqa: BLE001
        return None
    return result if isinstance(result, dict) else None


def safe_mc_name(name: Any) -> str:
    text = str(name or "")
    return text if MC_NAME_RE.match(text) else ""


def _format_command_result(result: Any) -> str:
    if isinstance(result, dict):
        executed = bool(result.get("executed"))
        output = _clean(str(result.get("output", "") or "")).strip()
        if executed:
            return "已执行：" + (output or "（无输出）")
        reason = output or _clean(str(result.get("reason", "") or "")) or "未知原因"
        return "执行失败：" + reason
    if isinstance(result, str) and result.strip():
        return _clean(result).strip()
    return "执行失败：模组返回了无法识别的结果"


_STATUS_QUERY_ALIASES = {
    "all": "overview",
    "概况": "overview",
    "全部": "overview",
    "服务器": "server",
    "status": "server",
    "server_status": "server",
    "在线": "players",
    "在线玩家": "players",
    "player_list": "players",
    "players_list": "players",
    "玩家列表": "players",
    "玩家": "player",
    "玩家详情": "player",
    "player_detail": "player",
    "角色": "character",
    "self": "character",
    "character_status": "character",
}
_STATUS_QUERY_NAMES = ("overview", "server", "players", "player", "character")

_CHARACTER_ACTION_ALIASES = {
    "sort": "sort_inventory",
    "commission_to_place": "commission",
    "move": "go",
    "look": "turn",
    "drop": "toss",
    "login": "online",
    "wake": "online",
    "tasks": "task_catalog",
    "focus": "focus_status",
    "长期目标": "focus_status",
    "focus_end": "focus_stop",
    "退出专注": "focus_stop",
    "结束专注": "focus_stop",
}
_PLACE_ACTION_ALIASES = {
    "查看": "list",
    "所有": "list",
    "配置列表": "list",
    "set": "update",
    "modify": "update",
    "edit": "update",
    "del": "remove",
    "delete": "remove",
    "删除": "remove",
    "添加": "add",
    "新增": "add",
    "登记": "add",
}

_CHARACTER_ACTION_NAMES = (
    "status",
    "inventory",
    "sort_inventory",
    "say",
    "go",
    "turn",
    "swim",
    "shield",
    "commission",
    "equip",
    "toss",
    "eat",
    "interact",
    "follow",
    "flee",
    "stop",
    "offline",
    "online",
    "task_catalog",
    "task_submit",
    "task_status",
    "task_cancel",
    "focus_set",
    "focus_status",
    "focus_pause",
    "focus_resume",
    "focus_stop",
)

# ADR 0002 §7 常驻元工具：mc_actions（目录）/ mc_do（统一执行）/ mc_observe（观察）/ mc_task（查询/取消）。
_ACTION_CATEGORY_ALIASES = {
    "all": "all",
    "全部": "all",
    "action": "actions",
    "actions": "actions",
    "动作": "actions",
    "基本动作": "actions",
    "task": "tasks",
    "tasks": "tasks",
    "任务": "tasks",
}
_TASK_ACTION_ALIASES = {
    "state": "status",
    "状态": "status",
    "cancel": "cancel",
    "stop": "cancel",
    "取消": "cancel",
    "叫停": "cancel",
    "append": "append",
    "note": "append",
    "追加": "append",
    "要求": "append",
    "plan": "plan",
    "计划": "plan",
    "改计划": "plan",
    "template": "template",
    "模板": "template",
    "组合模板": "template",
    "resume": "resume",
    "恢复": "resume",
    "继续": "resume",
}
_META_TOOL_NAMES = ("mc_actions", "mc_do", "mc_observe", "mc_task")
_TELL_TOOL_NAME = "mc_tell_user"
_FOCUS_END_TOOL_NAME = "mc_focus_end"
_ALL_TOOL_NAMES = (
    "mc_status",
    "mc_character",
    "mc_place",
    *_META_TOOL_NAMES,
    "mc_command_exec",
    _TELL_TOOL_NAME,
    _FOCUS_END_TOOL_NAME,
)
_CHARACTER_TOOL_NAMES = ("mc_character", "mc_place", *_META_TOOL_NAMES)
# 角色控制未启用时只保留只读查询；角色离线或链路未连接时只保留状态/唤醒类工具。
_READONLY_TOOL_NAMES = ("mc_status",)
_STATUS_WAKE_TOOL_NAMES = ("mc_status", "mc_character")
# 自主专注的唤醒回合只留判断处境需要的只读观察工具，动作走决定行。
_FOCUS_OBSERVE_TOOL_NAMES = ("mc_status", "mc_observe")


def _parse_tool_args(raw: Any, label: str = "args") -> tuple[dict[str, Any], str]:
    if raw is None:
        return {}, ""
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}, ""
        try:
            raw = json.loads(text)
        except (TypeError, ValueError):
            return {}, f"拒绝：{label} 不是合法 JSON 对象"
    if not isinstance(raw, dict):
        return {}, f"拒绝：{label} 必须是 JSON 对象（键值对）"
    return raw, ""


def _check_tool_arg_keys(args: dict[str, Any], allowed: tuple[str, ...]) -> str:
    extra = [str(key) for key in args if key not in allowed]
    if not extra:
        return ""
    allowed_text = "、".join(allowed) if allowed else "无"
    return f"拒绝：未知参数 {'、'.join(extra)}（可用参数：{allowed_text}）"


def _tool_number_arg(
    args: dict[str, Any], key: str, *, required: bool = True, default: float = 0.0
) -> tuple[float | None, str]:
    if key not in args or args[key] is None:
        if required:
            return None, f"拒绝：缺少必需参数 {key}"
        return float(default), ""
    value = args[key]
    if isinstance(value, bool):
        return None, f"拒绝：参数 {key} 必须是数字"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None, f"拒绝：参数 {key} 必须是数字"
    if not math.isfinite(number):
        return None, f"拒绝：参数 {key} 必须是有限数字"
    return number, ""


def _tool_int_arg(
    args: dict[str, Any],
    key: str,
    *,
    required: bool = True,
    default: int = 0,
    minimum: int | None = None,
) -> tuple[int | None, str]:
    number, err = _tool_number_arg(args, key, required=required, default=float(default))
    if err:
        return None, err
    assert number is not None
    if number != int(number):
        return None, f"拒绝：参数 {key} 必须是整数"
    value = int(number)
    if minimum is not None and value < minimum:
        return None, f"拒绝：参数 {key} 不能小于 {minimum}"
    return value, ""


def _tool_bool_arg(args: dict[str, Any], key: str, *, default: bool = False) -> tuple[bool, str]:
    if key not in args or args[key] is None:
        return bool(default), ""
    value = args[key]
    if isinstance(value, bool):
        return value, ""
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in {"true", "1", "yes", "on"}:
            return True, ""
        if norm in {"false", "0", "no", "off"}:
            return False, ""
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value), ""
    return False, f"拒绝：参数 {key} 必须是布尔值（true/false）"


def _tool_str_arg(
    args: dict[str, Any], key: str, *, required: bool = True, default: str = ""
) -> tuple[str | None, str]:
    if key not in args or args[key] is None:
        if required:
            return None, f"拒绝：缺少必需参数 {key}"
        return str(default), ""
    value = args[key]
    if isinstance(value, (dict, list, tuple, set)):
        return None, f"拒绝：参数 {key} 必须是字符串"
    text = str(value).strip()
    if required and not text:
        return None, f"拒绝：缺少必需参数 {key}"
    return text, ""


def _tool_xyz_arg(args: dict[str, Any]) -> tuple[tuple[float, float, float] | None, str]:
    x, err = _tool_number_arg(args, "x")
    if err:
        return None, err
    y, err = _tool_number_arg(args, "y")
    if err:
        return None, err
    z, err = _tool_number_arg(args, "z")
    if err:
        return None, err
    assert x is not None and y is not None and z is not None
    return (x, y, z), ""


def _autonomy_result_state(text: Any) -> tuple[bool, bool, str]:
    """把动作返回文本归为（成功, 中性, 失败说明）。"""

    body = str(text or "").strip()
    if not body:
        return False, False, "没有拿到执行结果"
    if "被叫停了" in body:
        return False, True, ""
    rejected_prefixes = (
        "没做成",
        "拒绝：",
        "拒绝:",
        "我现在不在线",
        "我现在死了",
        "当前执行后端不支持",
        "现在正忙",
        "受理结果未知",
        "没受理",
    )
    if body.startswith(rejected_prefixes) or "没做成" in body or "停下了" in body or "没受理" in body:
        return False, False, body[:160]
    return True, False, ""


def _append_temp_block(req: Any, text: str) -> None:
    """把临时块追加到本轮请求末尾（不写入会话历史，语义同 Cogito 的 mark_as_temp）。"""

    body = str(text or "").strip()
    if not body:
        return
    parts = getattr(req, "extra_user_content_parts", None)
    if isinstance(parts, list):
        part_cls = None
        for module_name in ("astrbot.core.agent.message", "astrbot.api.agents"):
            try:
                module = __import__(module_name, fromlist=["TextPart"])
                part_cls = getattr(module, "TextPart", None)
                if part_cls is not None:
                    break
            except Exception:  # noqa: BLE001
                continue
        if part_cls is not None:
            try:
                part = part_cls(text=body)
                if hasattr(part, "mark_as_temp"):
                    part = part.mark_as_temp()
                parts.append(part)
                return
            except Exception:  # noqa: BLE001
                pass
    req.system_prompt = (getattr(req, "system_prompt", "") or "") + "\n\n" + body


def _is_silent_placeholder(text: Any) -> bool:
    body = str(text or "").strip().strip("`").strip().strip("'\"").strip()
    return body.upper() == SILENT_TOKEN


def _result_plain_text(result: Any) -> str:
    if result is None:
        return ""
    if isinstance(result, str):
        return result.strip()
    getter = getattr(result, "get_plain_text", None)
    if callable(getter):
        try:
            return str(getter() or "").strip()
        except Exception:  # noqa: BLE001
            pass
    text = getattr(result, "text", "") or ""
    if text:
        return str(text).strip()
    chain = getattr(result, "chain", None)
    if isinstance(chain, (list, tuple)):
        parts = [str(getattr(item, "text", "") or "") for item in chain]
        return "".join(parts).strip()
    return ""


def _focus_json(ok: bool, error: str = "", message: str = "", **extra: Any) -> str:
    payload: dict[str, Any] = {"ok": bool(ok)}
    if error:
        payload["error"] = error
    if message:
        payload["message"] = message
    payload.update(extra)
    return json.dumps(payload, ensure_ascii=False)


async def _probe_character_for_tools(skills: Any) -> tuple[dict[str, Any] | None, bool]:
    """短超时探测角色是否在线；没有 probe_status 的轻量替身返回未探测。"""

    probe = getattr(skills, "probe_status", None) if skills is not None else None
    if not callable(probe):
        return None, False
    try:
        status = await asyncio.wait_for(probe(timeout=0.8), timeout=1.0)
    except Exception:  # noqa: BLE001
        return None, True
    return (status if isinstance(status, dict) else None), True


def _link_connected_for_tools(plugin: Any) -> bool:
    link = getattr(plugin, "link", None)
    if link is None:
        return True
    try:
        return bool(link.is_connected())
    except Exception:  # noqa: BLE001
        return False


@register(
    PLUGIN_NAME,
    "MorningStarBNN",
    "AstrBot × Minecraft 受控管理（LLM/ops 分流、白名单、审批、桥接）",
    "0.1.0",
)
class MCAgentPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.context = context
        self.raw_config: dict = dict(config or {})
        self.cfg: Config | None = None
        self.broken: str = ""
        self.link: LinkServer | OutboundLink | None = None
        self.router: TrafficRouter | None = None
        self.identity: IdentityService | None = None
        self.approval: ApprovalManager | None = None
        self.approval_channel: QQPrivateApprovalChannel | None = None
        self.approval_flow: ApprovalFlow | None = None
        self.policy_engine: PolicyEngine | None = None
        self.audit: AuditLog | None = None
        self.bridge: Bridge | None = None
        self.state: StateStore | None = None
        self.privacy: ConsentStore | None = None
        self.conversation: ConversationService | None = None
        self.player_client = None
        self.tasks: TaskManager | None = None
        self.goals: GoalManager | None = None
        self.focus: FocusManager | None = None
        self.skills: CharacterSkills | None = None
        self.task_notifier: TaskNotifier | None = None
        self.budget: BudgetManager | None = None
        self.autonomy: AutonomyRunner | None = None
        self._autonomy_lock = asyncio.Lock()
        self._autonomy_waiters: dict[str, asyncio.Future] = {}
        self._mc_turn_busy = False
        self._mc_turn_started = 0.0
        self._mc_turn_idle = asyncio.Event()
        self._mc_turn_idle.set()
        self._mc_turn_release_task: asyncio.Task | None = None
        self._started_at = 0.0
        self._last_stop_task: asyncio.Task | None = None
        self._mc_connected = False
        self._tasks: set[asyncio.Task] = set()
        self._started = False
        self._mc_chat_warned: set[str] = set()
        self._mc_chat_window_player = ""
        self._mc_chat_window_until = 0.0
        self._activity = ActivityLog()
        self._activity_link_session: Any = None
        self._activity_link_seen_gaps = 0
        self._pending_wake_events: list[dict[str, Any]] = []
        self._wake_store: WakeStore | None = None
        self._wake_flush_running = False
        self._focus_acted_turn = False
        self._focus_tell_last: dict[str, float] = {}
        self._wake_flush_task: asyncio.Task | None = None

        try:
            self._build()
        except ConfigError as exc:
            self.broken = str(exc)
            self.cfg = None
            logger.error(f"[mcagent] 配置无效，插件未启动（fail-closed）：{exc}")
        except Exception as exc:  # noqa: BLE001
            self.broken = str(exc)
            self.cfg = None
            logger.exception(f"[mcagent] 初始化失败，插件未启动：{exc}")

    # ------------------------------------------------------------------ setup
    def _resolve_data_dir(self) -> Path:
        configured = str(self.raw_config.get("data_dir") or "").strip()
        if configured:
            path = Path(configured).expanduser()
        else:
            try:
                path = Path(StarTools.get_data_dir(PLUGIN_NAME))
            except Exception:  # noqa: BLE001
                path = Path("data") / "plugin_data" / PLUGIN_NAME
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        return path

    def _build(self) -> None:
        data_dir = self._resolve_data_dir()
        raw = dict(self.raw_config)
        raw["data_dir"] = str(data_dir)
        cfg = load_config(raw, env=os.environ)
        self.cfg = cfg

        policy_path = Path(cfg.command_table_path) if cfg.command_table_path else (
            Path(__file__).resolve().parent / "protocol" / "command-policy.json"
        )
        policy = CommandPolicy.load(policy_path)

        audit_dir = Path(cfg.audit.dir) if cfg.audit.dir else data_dir / "audit"
        self.audit = AuditLog(audit_dir, enabled=cfg.audit.enabled, retention_days=cfg.audit.retention_days)
        self.identity = IdentityService(cfg, data_dir, unified_api=load_unified_api())
        if cfg.features.privacy or cfg.features.approval or cfg.features.embodiment:
            try:
                self.state = StateStore(data_dir / "mono-a.sqlite3")
            except Exception as exc:  # noqa: BLE001
                logger.error(f"[mcagent] 本地状态库初始化失败：{exc}")
                self.state = None
        if cfg.features.approval and self.state is None:
            # 审批决定不能以内存字典当重启依据：状态库不可用时直接关闭审批能力。
            logger.error("[mcagent] 审批已开启但本地状态库不可用，审批能力关闭（fail-closed）")
            cfg.features.approval = False
        if self.state is not None:
            self.tasks = TaskManager(self.state, stop_hook=self._stop_character)
            self._wake_store = WakeStore(self.state)
        try:
            self.goals = GoalManager(data_dir / "goals.json", audit=self.audit)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[mcagent] 目标记录初始化失败（目标功能关闭）：{exc}")
            self.goals = None
        try:
            self.focus = FocusManager(data_dir / "focus.json", config=cfg.autonomy, audit=self.audit)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[mcagent] 长期目标记录初始化失败（专注模式不可用）：{exc}")
            self.focus = None
        if cfg.features.embodiment and self.tasks is None:
            logger.error("[mcagent] 角色控制已开启但本地状态库不可用，角色控制关闭（fail-closed）")
            cfg.features.embodiment = False
        if cfg.features.embodiment:
            self.player_client = create_player_client(cfg.player_client)
            self.skills = CharacterSkills(
                self.player_client, self.tasks, config=cfg, audit=self.audit, goals=self.goals
            )
        if self.state is not None:
            self.budget = BudgetManager(
                self.state, daily_limit=int(cfg.budget.daily_autonomous_tokens)
            )
        if (
            cfg.autonomy.enabled
            and self.budget is not None
            and self.skills is not None
            and self.tasks is not None
        ):
            # 重启后从上一次自主回合的间隔重新计时，避免刚启动就立刻触发。
            self.autonomy = AutonomyRunner(
                cfg.autonomy, self.budget, state=AutonomyState(last_turn_at=time.time())
            )
        self.approval = ApprovalManager(cfg.approval, state=self.state)
        self.approval_channel = DualApprovalChannel(
            QQPrivateApprovalChannel(self._send_ops_private),
            MCPrivateApprovalChannel(self._send_mc_private_approval),
        )
        self.router = TrafficRouter(cfg.adapters)

        if cfg.small_ai.provider_id:
            small_ai = CallableSmallAI(self._call_small_ai, timeout_seconds=float(cfg.small_ai.timeout_seconds))
            if self.context.get_provider_by_id(cfg.small_ai.provider_id) is None:
                # 插件初始化时提供商可能尚未加载完成，真正调用时再解析。
                logger.info(
                    f"[mcagent] 小 AI 提供商 {cfg.small_ai.provider_id} 在插件初始化时尚未就绪，"
                    f"将在首次审查时解析；不可用时按 ai_unavailable_action={cfg.approval.ai_unavailable_action} 处理"
                )
        else:
            small_ai = UnavailableSmallAI()
            logger.warning("[mcagent] 未配置 small_ai.provider_id；T1 灰区命令按 ai_unavailable_action 处理")

        if cfg.link.mode == "client":
            self.link = OutboundLink(cfg, on_event=self._on_mc_event)
        else:
            self.link = LinkServer(cfg, on_event=self._on_mc_event)
        if self.skills is not None:
            # 地点登记/查询走同一条插件<->模组链路（place.* RPC）。
            self.skills.link = self.link
        if self.tasks is not None:
            self.task_notifier = TaskNotifier(
                self.tasks,
                config=cfg,
                skills=self.skills,
                identity=self.identity,
                link=self.link,
                send_qq=self._send_task_notification_qq,
                publish_mc=self._publish_task_notification_mc,
                wake_mc=self._wake_task_event_mc,
                audit=self.audit,
                logger=logger,
            )
        self.bridge = Bridge(
            cfg,
            self.identity,
            self.link,
            self.audit,
            send_to_ops_group=self._send_ops_group,
        )
        self.policy_engine = PolicyEngine(
            cfg, policy, self.approval, self.identity, small_ai, self.audit
        )
        self.approval_flow = ApprovalFlow(
            config=cfg,
            policy_engine=self.policy_engine,
            approval=self.approval,
            channel=self.approval_channel,
            audit=self.audit,
            execute_command=self._run_command,
            notify_origin=self._notify_origin,
        )
        if cfg.features.privacy and self.state is not None:
            try:
                self.privacy = ConsentStore(self.state, self.identity)
            except Exception as exc:  # noqa: BLE001
                logger.error(f"[mcagent] 隐私授权存储初始化失败（能力关闭）：{exc}")
                self.privacy = None
        if cfg.features.conversation:
            resolve_context = lambda: getattr(self, "context", None)  # noqa: E731
            self.conversation = ConversationService(
                cfg,
                self.identity,
                self.privacy,
                memory_hook=LivingMemoryMemoryHook(cfg, resolve_context),
                participation_hook=CompanionParticipationHook(cfg, resolve_context),
            )
            if self.privacy is None:
                logger.warning(
                    "[mcagent] features.conversation 已开启但隐私授权存储不可用："
                    "仅公开放行、私密召回保持关闭（fail-closed）"
                )

        _OPS_ADAPTER_IDS.clear()
        _OPS_ADAPTER_IDS.update(cfg.adapters.ops)
        _LLM_ADAPTER_IDS.clear()
        _LLM_ADAPTER_IDS.update(cfg.adapters.llm)

        mc_platform.attach_existing_platform(
            getattr(getattr(self, "context", None), "platform_manager", None)
        )
        mc_platform.set_mc_chat_sender(self._deliver_mc_chat)
        if cfg.mc_chat.bot_names and MC_PLATFORM_ID not in cfg.adapters.llm:
            self._warn_mc_chat_once(
                "not_in_llm",
                f"{MC_PLATFORM_ID} 不在 adapters.llm：MC 公屏消息入口不生效（QQ 对话不受影响）",
            )

        if cfg.adapters.ops and not cfg.bridge.ops_group_id:
            logger.warning("[mcagent] bridge.ops_group_id 为空：群内绑定、桥接与管理指令一律不消费（fail-closed）")
        if cfg.security.unsafe_allow_plaintext_remote and not cfg.tls.enabled and not cfg.is_loopback():
            logger.warning("[mcagent] 已开启 unsafe_allow_plaintext_remote：跨机明文传输不受保护")
        target = (
            f"target={cfg.link.host}:{cfg.link.port}{cfg.link.path}"
            if cfg.link.mode == "client"
            else f"listen={cfg.link.host}:{cfg.link.port}{cfg.link.path}"
        )
        logger.info(
            f"[mcagent] 已加载配置：mode={cfg.link.mode} {target} "
            f"tls={cfg.tls.enabled} llm={cfg.adapters.llm} ops={cfg.adapters.ops}"
        )
        identities = [
            f"{admin.name or '?'}@{ident['adapter_id']}/{ident['user_id']}"
            for admin in cfg.admins
            for ident in admin.identities
        ]
        logger.info(f"[mcagent] 管理员 {len(cfg.admins)} 个，身份 {len(identities)} 条：{identities or '无'}")

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _stop_character(self, task_id: str) -> None:
        """TaskManager.stop_hook: send the stop signal to the body immediately.

        The task row is already persisted as ``stopped`` before this hook runs;
        the signal is not queued behind any model request (ADR 0001 §2.3).  If
        scheduling fails the error propagates so TaskManager reports it and the
        caller can re-check ``/status`` instead of re-sending the action.
        """

        client = self.player_client
        if client is None:
            raise RuntimeError("角色执行后端未配置")
        loop = asyncio.get_running_loop()
        task = loop.create_task(self._send_character_stop(task_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        self._last_stop_task = task

    async def _send_character_stop(self, task_id: str) -> None:
        run_id = ""
        try:
            if self.tasks is not None:
                task = self.tasks.get(task_id)
                run_id = str(task.get("run_id") or "") if task else ""
        except Exception:  # noqa: BLE001
            run_id = ""
        try:
            if run_id and callable(getattr(self.player_client, "task_cancel", None)):
                # 任务运行：先走任务取消路由（内核递归取消当前原语并停止动作）。
                await self.player_client.task_cancel(run_id, reason="cancelled")
            else:
                await self.player_client.stop(request_id=task_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[mcagent] 发送角色停止信号失败 task={task_id}: {exc}")
            if run_id and callable(getattr(self.player_client, "stop", None)):
                try:
                    await self.player_client.stop(request_id=task_id)
                except Exception:  # noqa: BLE001
                    pass

    async def initialize(self) -> None:
        if self.cfg is None or self.link is None:
            logger.error(f"[mcagent] 跳过启动：{self.broken or '配置无效'}")
            return
        _install_link_log_bridge()
        if self.audit is not None:
            try:
                self.audit.cleanup()
            except Exception:  # noqa: BLE001
                pass
        try:
            await self.link.start()
            self._started = True
            self._started_at = time.monotonic()
            if self.cfg.link.mode == "client":
                logger.info(
                    f"[mcagent] WS 客户端已启动，正在连接模组："
                    f"{self.cfg.link.host}:{self.cfg.link.port}{self.cfg.link.path} "
                    f"(tls={self.cfg.tls.enabled})"
                )
            else:
                logger.info(f"[mcagent] WS 服务已启动：{self.cfg.link.host}:{self.link.port}{self.cfg.link.path}")
        except Exception as exc:  # noqa: BLE001
            self.broken = f"WS 链路启动失败：{exc}"
            logger.error(f"[mcagent] {self.broken}")
            return
        self._spawn(self._maintenance_loop())
        _maybe_schedule_wake_flush(self)

    async def terminate(self) -> None:
        now = time.monotonic()
        if not _mc_chat_window_expire(self, now) and str(
            getattr(self, "_mc_chat_window_player", "") or ""
        ):
            _mc_chat_window_close(self, "reload", now)
        for task in list(self._tasks):
            task.cancel()
        self._tasks.clear()
        mc_platform.clear_mc_chat_sender(self._deliver_mc_chat)
        if self.link is not None:
            try:
                await self.link.stop()
            except Exception:  # noqa: BLE001
                logger.exception("[mcagent] 关闭 WS 链路时出错")
        self._started = False

    async def _maintenance_loop(self) -> None:
        while True:
            await asyncio.sleep(5)
            try:
                if self.approval is not None:
                    self.approval.expire_stale()
                await self._sync_online_state()
                _mc_chat_window_expire(self)
                self._check_mc_chat_platform()
                await self._poll_task_notifications()
                _expire_pending_wakes(self)
                _maybe_schedule_wake_flush(self)
                self._maybe_spawn_autonomy()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("[mcagent] 维护任务出错")

    async def _poll_task_notifications(self) -> None:
        notifier = self.task_notifier
        if notifier is None:
            return
        try:
            await notifier.poll_once()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("[mcagent] 任务通知轮询出错")

    def _platform_load_pending(self) -> bool:
        started_at = float(getattr(self, "_started_at", 0.0) or 0.0)
        return started_at <= 0 or time.monotonic() - started_at < PLATFORM_LOAD_GRACE_SECONDS

    def _check_mc_chat_platform(self) -> None:
        cfg = self.cfg
        if cfg is None or not cfg.mc_chat.bot_names:
            return
        if MC_PLATFORM_ID not in cfg.adapters.llm:
            return
        if mc_platform.current_mc_platform() is None:
            if self._platform_load_pending():
                return
            self._warn_mc_chat_once(
                "platform_missing",
                f"AstrBot 中没有启用的 {MC_PLATFORM_ID} 平台实例：MC 公屏消息入口不生效（QQ 对话不受影响）",
            )

    # ------------------------------------------------------------------ autonomy
    def _mc_turn_active(self) -> bool:
        if not self._mc_turn_busy:
            return False
        if self._mc_turn_started and time.monotonic() - self._mc_turn_started > MC_TURN_STALE_SECONDS:
            self._end_mc_turn()
            return False
        return True

    def _cancel_mc_turn_release(self) -> None:
        task = getattr(self, "_mc_turn_release_task", None)
        if task is not None and not task.done():
            try:
                current = asyncio.current_task()
            except RuntimeError:
                current = None
            if task is not current:
                task.cancel()
        self._mc_turn_release_task = None

    def _begin_mc_turn(self) -> None:
        self._cancel_mc_turn_release()
        self._mc_turn_busy = True
        self._mc_turn_started = time.monotonic()
        self._mc_turn_idle.clear()

    def _end_mc_turn(self) -> None:
        self._mc_turn_release_task = None
        self._mc_turn_busy = False
        self._mc_turn_started = 0.0
        self._mc_turn_idle.set()
        _maybe_schedule_wake_flush(self)

    def _schedule_mc_turn_release(self) -> None:
        self._cancel_mc_turn_release()

        async def release() -> None:
            try:
                await asyncio.sleep(MC_TURN_SETTLE_SECONDS)
            except asyncio.CancelledError:
                return
            if self._mc_turn_busy:
                self._end_mc_turn()

        self._mc_turn_release_task = self._spawn(release())

    @staticmethod
    def _autonomy_turn_id(event: AstrMessageEvent) -> str:
        """自主回合事件标记：4.28 走 CronMessageEvent extra，4.30 走 wake_main_agent 的 source_id。"""

        try:
            extra = event.get_extra("mcagent_autonomy")
        except Exception:  # noqa: BLE001
            extra = None
        if isinstance(extra, str) and extra:
            return extra
        if getattr(event, "source", "") == "plugin":
            source_id = str(getattr(event, "source_id", "") or "")
            if source_id.startswith(AUTONOMY_SOURCE_PREFIX):
                return source_id[len(AUTONOMY_SOURCE_PREFIX):]
        return ""

    @filter.on_llm_response()
    async def on_llm_response(self, event: AstrMessageEvent, resp: Any, **kwargs: Any) -> None:
        turn_id = self._autonomy_turn_id(event)
        if not turn_id:
            return
        waiter = self._autonomy_waiters.get(turn_id)
        if waiter is None or waiter.done():
            return
        if getattr(resp, "tools_call_name", None):
            return
        text = str(getattr(resp, "completion_text", "") or "")
        usage = getattr(resp, "usage", None)
        input_tokens: int | None = None
        output_tokens: int | None = None
        if usage is not None:
            try:
                input_tokens = int(getattr(usage, "input_other", 0) or 0) + int(
                    getattr(usage, "input_cached", 0) or 0
                )
                output_tokens = int(getattr(usage, "output", 0) or 0)
            except (TypeError, ValueError):
                input_tokens = output_tokens = None
        waiter.set_result(ModelReply(text, input_tokens, output_tokens))

    @filter.on_decorating_result(priority=1000000)
    async def on_autonomy_result(self, event: AstrMessageEvent) -> None:
        """自主回合的模型输出是决定行，由插件解析执行，不能直接发到 MC 公屏。

        专注模式下由游戏事件触发的回合，模型回复只作为本轮笔记保存，不发到会话。
        必须早于会直接发送分段的插件（如自定义分段回复）执行，否则清结果无效。
        """

        autonomy_turn = self._autonomy_turn_id(event)
        focus_turn = False
        try:
            focus_turn = bool(event.get_extra("mcagent_focus_turn"))
        except Exception:  # noqa: BLE001
            focus_turn = False
        kind = MCAgentPlugin._focus_turn_kind(self, event, autonomy_turn)
        if focus_turn or kind == "wake":
            mgr = getattr(self, "focus", None)
            focus = mgr.active() if mgr is not None else None
            if focus is not None:
                result = None
                getter = getattr(event, "get_result", None)
                if callable(getter):
                    try:
                        result = getter()
                    except Exception:  # noqa: BLE001
                        result = None
                text = _result_plain_text(result)
                if text:
                    mgr.record_reply_note(text)
                event.clear_result()
                return
        if autonomy_turn:
            event.clear_result()
            return
        # 模型在普通回合也可能只回一个 [SILENT] 占位；这是协议记号，不能当正文发出去。
        result = None
        getter = getattr(event, "get_result", None)
        if callable(getter):
            try:
                result = getter()
            except Exception:  # noqa: BLE001
                result = None
        if _is_silent_placeholder(_result_plain_text(result)):
            event.clear_result()
            try:
                platform_id = event.get_platform_id()
            except Exception:  # noqa: BLE001
                platform_id = ""
            self._autonomy_audit({"kind": "mc_chat.silent_dropped", "platform": str(platform_id or "")})

    @filter.on_decorating_result(priority=-1000000)
    async def on_turn_decorated(self, event: AstrMessageEvent) -> None:
        """整轮发送收尾后释放 MC 会话锁；必须排在分段回复插件之后，等它保存完历史。"""

        if not self._mc_turn_busy:
            return
        try:
            platform_id = event.get_platform_id()
        except Exception:  # noqa: BLE001
            platform_id = ""
        if platform_id == MC_PLATFORM_ID or self._autonomy_turn_id(event):
            self._end_mc_turn()

    @filter.on_agent_done()
    async def on_agent_done(self, event: AstrMessageEvent, *args: Any, **kwargs: Any) -> None:
        try:
            await MCAgentPlugin._handle_focus_after_turn(self, event)
        except Exception:  # noqa: BLE001
            logger.exception("[mcagent] 专注回合收尾出错")
        if not self._mc_turn_busy:
            return
        try:
            platform_id = event.get_platform_id()
        except Exception:  # noqa: BLE001
            platform_id = ""
        if platform_id == MC_PLATFORM_ID or self._autonomy_turn_id(event):
            self._schedule_mc_turn_release()

    # ------------------------------------------------------------------ focus mode (Cogito 语义)
    def _focus_turn_kind(self, event: Any, autonomy_turn: str) -> str:
        """返回本轮与专注模式的关系：wake（游戏事件触发）/ user（用户消息）/ ""（未专注）。"""

        mgr = getattr(self, "focus", None)
        cfg = getattr(self, "cfg", None)
        if mgr is None or cfg is None:
            return ""
        if not bool(getattr(getattr(cfg, "autonomy", None), "focus_enabled", False)):
            return ""
        if mgr.active() is None:
            return ""
        if autonomy_turn:
            return "wake"
        try:
            adapter_id = event.get_platform_id()
        except Exception:  # noqa: BLE001
            adapter_id = ""
        if adapter_id == MC_PLATFORM_ID:
            try:
                if event.get_extra("mcagent_event_wake") or event.get_extra("mcagent_mc_event"):
                    return "wake"
            except Exception:  # noqa: BLE001
                pass
        return "user"

    def _quiet_tool_status(self, event: Any) -> None:
        """专注事件回合里把工具调用状态、统计和思考类侧消息挡在会话外（同 Cogito）。"""

        original = getattr(event, "send", None)
        if original is None or getattr(event, "_mcagent_focus_quiet", False):
            return
        try:
            event._mcagent_focus_quiet = True
        except Exception:  # noqa: BLE001
            pass

        async def send(message: Any) -> None:
            mgr = getattr(self, "focus", None)
            if getattr(message, "type", None) in FOCUS_QUIET_TYPES and mgr is not None and mgr.active() is not None:
                return
            await original(message)

        try:
            event.send = send
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _focus_paused_line(reason: Any) -> str:
        body = _clean(reason, 120)
        return (
            f"专注模式暂停了：{body}。现在回到普通模式，你的回复会直接发给用户：告诉用户现在的情况。"
            "用户可以恢复专注让你继续。"
        )

    async def _focus_wake_model(self, text: str) -> bool:
        """经现有唤醒入口通知模型（忙时进待发队列，空闲时直接发事件唤醒）。"""

        body = str(text or "").strip()
        if not body:
            return False
        try:
            if _turn_active(self):
                _enqueue_pending_wake(self, {"source": "focus", "text": body, "fallback": body, "task": None})
                self._autonomy_audit({"kind": "focus.wake", "queued": True, "text": sanitize_text(body, 200)})
                return True
            published = await _publish_mc_wake_event(self, body)
            if not published:
                _activity_of(self).add(body)
            self._autonomy_audit(
                {"kind": "focus.wake", "published": bool(published), "text": sanitize_text(body, 200)}
            )
            return bool(published)
        except Exception as exc:  # noqa: BLE001
            self._autonomy_audit({"kind": "focus.wake", "ok": False, "error": sanitize_text(str(exc), 120)})
            return False

    async def _notify_focus_paused(self, reminder: str, reason: Any, *, wake: bool = True) -> None:
        speak = getattr(self, "_focus_speak", None)
        if callable(speak):
            await speak(reminder)
        else:
            await MCAgentPlugin._focus_speak(self, reminder)
        if wake:
            waker = getattr(self, "_focus_wake_model", None)
            line = MCAgentPlugin._focus_paused_line(reason)
            if callable(waker):
                await waker(line)
            else:
                await MCAgentPlugin._focus_wake_model(self, line)

    async def _pause_focus(self, reason: Any, *, trigger: str = "manual", wake: bool = False) -> bool:
        mgr = getattr(self, "focus", None)
        if mgr is None:
            return False
        result = mgr.pause(reason, trigger=trigger)
        if not result.ok:
            return False
        focus = result.focus or {}
        goal = str(focus.get("objective") or focus.get("goal") or "")
        reminder = limit_reminder(goal, _clean(reason, 120))
        await MCAgentPlugin._notify_focus_paused(self, reminder, reason, wake=wake)
        return True

    def _focus_game_busy(self) -> bool:
        """游戏里是否还有在做的目标（活动任务、排队/挂起任务或活动计划目标）。"""

        tasks = getattr(self, "tasks", None)
        if tasks is not None:
            try:
                if tasks.active_task() is not None:
                    return True
            except Exception:  # noqa: BLE001
                pass
            try:
                for task in tasks.list_tasks():
                    if not isinstance(task, dict):
                        continue
                    status = str(task.get("status") or "")
                    run_status = str(task.get("run_status") or "")
                    if status in ("running", "queued") or (status == "paused" and run_status == "suspended"):
                        return True
            except Exception:  # noqa: BLE001
                pass
        goals = getattr(self, "goals", None)
        if goals is not None:
            try:
                if goals.active_goal() is not None:
                    return True
            except Exception:  # noqa: BLE001
                pass
        return False

    async def _handle_focus_after_turn(self, event: Any) -> None:
        """专注回合结束：没下达新目标且游戏里没在做的目标时先提醒一次，连续两轮则暂停。"""

        mgr = getattr(self, "focus", None)
        cfg = getattr(self, "cfg", None)
        if mgr is None or cfg is None:
            return
        if not bool(getattr(getattr(cfg, "autonomy", None), "focus_enabled", False)):
            return
        autonomy_turn = self._autonomy_turn_id(event)
        kind = MCAgentPlugin._focus_turn_kind(self, event, autonomy_turn)
        is_focus_turn = kind == "wake"
        if not is_focus_turn:
            try:
                is_focus_turn = bool(event.get_extra("mcagent_focus_turn"))
            except Exception:  # noqa: BLE001
                is_focus_turn = False
        if not is_focus_turn:
            return
        focus = mgr.active()
        if focus is None:
            return
        acted = bool(getattr(self, "_focus_acted_turn", False))
        self._focus_acted_turn = False
        if acted:
            mgr.clear_nudged()
            return
        if MCAgentPlugin._focus_game_busy(self):
            return
        if not int(focus.get("nudged") or 0):
            mgr.mark_nudged()
            reminder = (
                "你上一轮没有下达新目标，游戏里现在也没有在做的目标，所以不会再有游戏事件来唤醒你。"
                "要继续就下达下一个具体目标（TASK / GO 或角色工具）；总目标做完了或者做不下去了，就退出专注模式。"
            )
            waker = getattr(self, "_focus_wake_model", None)
            if callable(waker):
                await waker(reminder)
            else:
                await MCAgentPlugin._focus_wake_model(self, reminder)
            return
        reason = "连着两轮没有下达新目标，游戏里也没有在做的目标"
        pauser = getattr(self, "_pause_focus", None)
        if callable(pauser):
            await pauser(reason, trigger="idle", wake=False)
        else:
            await MCAgentPlugin._pause_focus(self, reason, trigger="idle", wake=False)

    def _maybe_spawn_autonomy(self) -> None:
        if self.autonomy is None or self._autonomy_lock.locked():
            return
        self._spawn(self._autonomy_cycle())

    async def _autonomy_cycle(self) -> None:
        async with self._autonomy_lock:
            try:
                await self._maybe_run_autonomy()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("[mcagent] 自主活动回合出错")

    def _mc_server(self) -> tuple[str, str]:
        session = getattr(self.link, "session", None) if self.link is not None else None
        key = str(getattr(session, "node_id", "") or "").strip()
        name = str(getattr(session, "server_name", "") or "").strip() or key
        return key, name

    async def _autonomy_players(self) -> list[dict[str, Any]]:
        if self.link is None or self.cfg is None or not self.link.is_connected():
            return []
        try:
            result = await self.link.request(
                "players.list", {}, timeout=float(self.cfg.link.request_timeout_seconds)
            )
        except Exception:  # noqa: BLE001
            return []
        players = result.get("players") if isinstance(result, dict) else None
        if not isinstance(players, list):
            return []
        return [item for item in players if isinstance(item, dict)]

    def _has_suspended_task(self) -> bool:
        if self.tasks is None:
            return False
        return any(
            str(task.get("status") or "") == "paused"
            and str(task.get("run_status") or "") == "suspended"
            for task in self.tasks.list_tasks()
        )

    def _latest_finished_task(self, runner: AutonomyRunner) -> dict[str, Any] | None:
        if self.tasks is None:
            return None
        last = runner.state.last_turn_at
        if last is None:
            return None
        best: dict[str, Any] | None = None
        for task in self.tasks.list_tasks():
            status = str(task.get("status") or "")
            run_status = str(task.get("run_status") or "")
            natural = status in ("completed", "failed") or (
                status == "paused" and run_status == "blocked"
            )
            if not natural:
                continue
            try:
                updated = float(task.get("updated_at") or 0)
            except (TypeError, ValueError):
                continue
            if updated <= float(last):
                continue
            if best is None or updated >= float(best.get("updated_at") or 0):
                best = task
        return best

    def _autonomy_audit(self, record: dict[str, Any]) -> None:
        if self.audit is None:
            return
        try:
            self.audit.write(record)
        except Exception:  # noqa: BLE001
            pass

    async def _queue_autonomy_turn(self, turn_id: str, prompt: str, server_id: str) -> None:
        session_id = mc_platform.session_id_for_server(server_id)
        umo = f"{MC_PLATFORM_ID}:{MessageType.GROUP_MESSAGE.value}:{session_id}"
        try:
            from astrbot.core.agent_wakeup import wake_main_agent
        except Exception:  # noqa: BLE001
            wake_main_agent = None
        if wake_main_agent is not None:
            await wake_main_agent(
                self.context,
                umo=umo,
                user_prompt=prompt,
                source="plugin",
                source_id=f"{AUTONOMY_SOURCE_PREFIX}{turn_id}",
                role="member",
            )
            return
        from astrbot.core.cron.events import CronMessageEvent

        session = MessageSession.from_str(umo)
        event = CronMessageEvent(
            context=self.context,
            session=session,
            message=prompt,
            extras={"mcagent_autonomy": turn_id},
            message_type=MessageType.GROUP_MESSAGE,
        )
        await self.context.get_event_queue().put(event)

    async def _autonomy_decide(self, turn_id: str, server_id: str, prompt: str) -> ModelReply:
        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        self._autonomy_waiters[turn_id] = future
        self._begin_mc_turn()
        try:
            await self._queue_autonomy_turn(turn_id, prompt, server_id)
            try:
                return await asyncio.wait_for(future, timeout=AUTONOMY_TURN_TIMEOUT)
            except asyncio.TimeoutError as exc:
                raise RuntimeError("autonomy model turn timed out") from exc
        except BaseException:
            self._end_mc_turn()
            raise
        finally:
            self._autonomy_waiters.pop(turn_id, None)

    async def _maybe_run_autonomy(self) -> None:
        runner = self.autonomy
        cfg = self.cfg
        if runner is None or cfg is None or self.skills is None or self.tasks is None:
            return
        if MC_PLATFORM_ID not in cfg.adapters.llm:
            self._warn_mc_chat_once(
                "autonomy_not_in_llm",
                f"{MC_PLATFORM_ID} 不在 adapters.llm：自主活动不生效",
            )
            return
        if mc_platform.current_mc_platform() is None:
            if not self._platform_load_pending():
                self._warn_mc_chat_once(
                    "autonomy_platform_missing",
                    f"AstrBot 中没有启用的 {MC_PLATFORM_ID} 平台实例：自主活动不生效",
                )
            return
        if self.tasks.active_task() is not None or self._has_suspended_task():
            return
        if self._mc_turn_active():
            return
        focus_mgr = getattr(self, "focus", None)
        focus_on = bool(cfg.autonomy.focus_enabled and focus_mgr is not None)
        current_focus = focus_mgr.current() if focus_on else None
        if focus_on and current_focus is not None and current_focus.get("status") == "paused":
            return
        active_focus = (
            current_focus
            if focus_on and current_focus is not None and current_focus.get("status") == "active"
            else None
        )
        status = await self.skills.probe_status()
        if not isinstance(status, dict):
            return
        self_name = character_name_from_status(status)
        self_names = (self_name,) if self_name else ()
        players = await self._autonomy_players()
        check = runner.check_trigger(
            character=status,
            current_task=None,
            players=players,
            self_names=self_names,
        )
        if not check.ok:
            return
        if active_focus is not None:
            limit_hit = focus_mgr.pause_if_limit_reached()
            if limit_hit is not None:
                self._autonomy_audit(
                    {
                        "kind": "focus.limit_paused",
                        "reason": sanitize_text(str(limit_hit.get("reason") or ""), 120),
                    }
                )
                await self._focus_speak(str(limit_hit.get("reminder") or ""))
                return
            active_focus = focus_mgr.current() or active_focus
        recent = self._latest_finished_task(runner)
        trigger = TRIGGER_TASK_FINISHED if recent is not None else TRIGGER_IDLE
        allowed = list(cfg.autonomy.allowed_tasks)
        registered = await self.skills.task_names() if allowed else []
        catalog = await self.skills.task_catalog() if allowed else ""
        places = await self.skills.all_places()
        inputs = TurnInputs(
            character_status=status,
            current_task=None,
            players=players,
            allowed_tasks=allowed,
            registered_tasks=registered,
            task_catalog_text=catalog,
            places=places,
            recent_task=recent,
            self_names=self_names,
            trigger=trigger,
            focus=active_focus,
        )
        server_id, _server_name = self._mc_server()
        turn_id = f"autonomy-{uuid.uuid4().hex[:12]}"

        if self._mc_turn_active():
            return
        _note_link_gap_activity(self)
        activity_text = _activity_of(self).render(drain=True)
        inputs.snapshot = await collect_snapshot(
            skills=self.skills,
            tasks=self.tasks,
            goals=getattr(self, "goals", None),
            activity=activity_text,
            status=status,
            status_loaded=True,
            places=places,
            places_loaded=True,
            config=self.cfg,
        )

        async def decide(context: str) -> ModelReply:
            return await self._autonomy_decide(turn_id, server_id, context)

        if active_focus is not None:
            self._focus_acted_turn = False
        outcome = await runner.run_turn(inputs, decide, call_id=turn_id)
        if active_focus is not None:
            if outcome.ran:
                round_no = focus_mgr.record_turn()
                await self._handle_focus_round(outcome, focus_mgr, round_no, recent)
        elif outcome.ran:
            await self._execute_autonomy_decision(outcome.decision)
        self._autonomy_audit(
            {
                "kind": "autonomy.turn",
                "trigger": outcome.trigger,
                "ran": bool(outcome.ran),
                "action": outcome.decision.action if outcome.decision is not None else "",
                "reason": sanitize_text(outcome.reason, 120),
                "call_id": outcome.call_id,
                "settled": bool(outcome.settled),
            }
        )

    async def _handle_focus_round(
        self,
        outcome: Any,
        focus_mgr: FocusManager,
        round_no: int,
        recent: dict[str, Any] | None,
    ) -> None:
        decision = outcome.decision
        if outcome.reason == "model_unavailable" or decision is None:
            focus_mgr.add_note("模型不可用，这轮没有拿到决定", turn=round_no)
            failure = focus_mgr.record_failure("模型不可用")
            if failure.paused:
                await MCAgentPlugin._notify_focus_paused(
                    self, failure.reminder, f"连续失败 {failure.count} 次", wake=True
                )
            return
        if decision.action == ACTION_DONE:
            if str(decision.note or "").strip():
                focus_mgr.add_note(decision.note, turn=round_no)
            completed = focus_mgr.complete(decision.text)
            if completed.ok:
                await self._focus_speak(decision.text, kind="focus.completed_notice")
            return
        result = await self._execute_autonomy_decision(decision)
        note = str(decision.note or "").strip() or default_note_for(decision)
        focus_mgr.add_note(note, turn=round_no)
        failure_detail = ""
        success = False
        if decision.action == ACTION_ABANDON:
            failure_detail = decision.reason or "决定被拒绝"
        elif decision.action == ACTION_TASK:
            if isinstance(result, dict) and result.get("accepted"):
                success = True
            elif isinstance(result, dict) and result.get("neutral"):
                pass
            else:
                failure_detail = str((result or {}).get("detail") or "任务提交被拒绝")
        elif decision.action == ACTION_GO_PLACE:
            if isinstance(result, dict) and result.get("ok"):
                success = True
            elif isinstance(result, dict) and result.get("neutral"):
                pass
            else:
                failure_detail = str((result or {}).get("detail") or "前往地点失败")
        elif decision.action == ACTION_SAY:
            if isinstance(result, dict) and result.get("ok"):
                success = True
            else:
                failure_detail = str((result or {}).get("detail") or "发言失败")
        if isinstance(recent, dict) and str(recent.get("source") or "") == "autonomous":
            status = str(recent.get("status") or "")
            run_status = str(recent.get("run_status") or "")
            if status == "failed" or (status == "paused" and run_status == "blocked"):
                failure_detail = failure_detail or "自主任务失败或缺料停下"
            elif status == "completed":
                success = True
        if failure_detail:
            failure = focus_mgr.record_failure(failure_detail)
            if failure.paused:
                await MCAgentPlugin._notify_focus_paused(
                    self, failure.reminder, f"连续失败 {failure.count} 次", wake=True
                )
        elif success:
            focus_mgr.record_success()
            if decision.action in (ACTION_TASK, ACTION_GO_PLACE):
                self._focus_acted_turn = True

    async def _focus_speak(self, text: str, *, kind: str = "focus.reminder") -> None:
        body = str(text or "").strip()
        if not body:
            return
        self._autonomy_audit({"kind": kind, "text": sanitize_text(body, 200)})
        try:
            await self._autonomy_say(body)
        except Exception as exc:  # noqa: BLE001
            self._autonomy_audit({"kind": "focus.notify.failed", "error": sanitize_text(str(exc), 120)})

    async def _execute_autonomy_decision(self, decision: Any) -> dict[str, Any]:
        cfg = self.cfg
        if decision is None or cfg is None or self.skills is None:
            return {}
        action = str(getattr(decision, "action", "") or "")
        if action == ACTION_TASK:
            text = await self.skills.submit_task(
                decision.task,
                decision.params,
                requester="autonomy",
                origin_kind="autonomous",
                origin_ref="",
                source="autonomous",
                priority=AUTONOMOUS_PRIORITY,
            )
            self._autonomy_audit(
                {
                    "kind": "autonomy.action",
                    "action": "task",
                    "task": decision.task,
                    "result": sanitize_text(text, 160),
                }
            )
            ok, neutral, detail = _autonomy_result_state(text)
            return {"action": "task", "ok": ok, "accepted": ok, "neutral": neutral, "detail": detail}
        if action == ACTION_GO_PLACE:
            text = await self.skills.run_do(
                "go_to",
                {"place": decision.place},
                requester="autonomy",
                origin_kind="",
                source="autonomous",
                priority=AUTONOMOUS_PRIORITY,
            )
            self._autonomy_audit(
                {
                    "kind": "autonomy.action",
                    "action": "go_place",
                    "place": decision.place,
                    "result": sanitize_text(text, 160),
                }
            )
            ok, neutral, detail = _autonomy_result_state(text)
            return {"action": "go_place", "ok": ok, "neutral": neutral, "detail": detail}
        if action == ACTION_SAY:
            try:
                await self._autonomy_say(decision.text)
            except Exception as exc:  # noqa: BLE001
                detail = sanitize_text(str(exc), 120)
                self._autonomy_audit({"kind": "autonomy.action", "action": "say", "ok": False, "reason": detail})
                return {"action": "say", "ok": False, "detail": detail}
            return {"action": "say", "ok": True, "detail": ""}
        if action == ACTION_SILENT:
            self._autonomy_audit({"kind": "autonomy.action", "action": "silent"})
            return {"action": "silent", "ok": True, "neutral": True, "detail": ""}
        self._autonomy_audit(
            {
                "kind": "autonomy.action",
                "action": action or "abandon",
                "reason": sanitize_text(getattr(decision, "reason", ""), 120),
            }
        )
        return {
            "action": action or "abandon",
            "ok": False,
            "detail": str(getattr(decision, "reason", "") or "决定被拒绝"),
        }

    async def _autonomy_say(self, text: str) -> None:
        cfg = self.cfg
        body = str(text or "").strip()
        if not body or cfg is None or self.skills is None:
            return
        if cfg.autonomy.speak_mc:
            result = await self.skills.say(body)
            self._autonomy_audit(
                {
                    "kind": "autonomy.action",
                    "action": "say",
                    "channel": "mc",
                    "result": sanitize_text(str(result), 120),
                }
            )
        if cfg.autonomy.speak_qq:
            umo = self._owner_umo()
            if umo:
                ok = await self._send_task_notification_qq(umo, body)
                self._autonomy_audit(
                    {"kind": "autonomy.action", "action": "say", "channel": "qq", "ok": bool(ok)}
                )
            else:
                self._autonomy_audit(
                    {
                        "kind": "autonomy.action",
                        "action": "say",
                        "channel": "qq",
                        "ok": False,
                        "reason": "owner_missing",
                    }
                )
        if not cfg.autonomy.speak_mc and not cfg.autonomy.speak_qq:
            self._autonomy_audit(
                {"kind": "autonomy.action", "action": "say", "channel": "none"}
            )

    def _owner_umo(self) -> str:
        cfg = self.cfg
        if cfg is None or self.identity is None:
            return ""
        owner = str(cfg.owner_name or "").strip()
        if not owner:
            return ""
        found = self.identity.ops_identity(owner)
        if isinstance(found, (tuple, list)) and len(found) == 2 and found[0] and found[1]:
            return f"{found[0]}:FriendMessage:{found[1]}"
        return ""

    async def _sync_online_state(self) -> None:
        """Reconcile online roster on connect / reconnect transitions (G02d)."""

        if self.identity is None or self.link is None or self.cfg is None:
            return
        connected = bool(self.link.is_connected())
        if not connected:
            if self._mc_connected:
                self.identity.mark_online_unknown()
            self._mc_connected = False
            return
        _note_link_gap_activity(self)
        if self._mc_connected:
            return
        try:
            result = await self.link.request(
                "players.list", {}, timeout=float(self.cfg.link.request_timeout_seconds)
            )
        except Exception:  # noqa: BLE001
            self.identity.mark_online_unknown()
            return
        players = result.get("players", []) if isinstance(result, dict) else []
        self.identity.sync_online(players)
        self._mc_connected = True

    # ------------------------------------------------------------------ senders
    async def _send_ops_private(self, adapter_id: str, user_id: str, text: str) -> bool:
        platform = self.context.get_platform_inst(adapter_id)
        if platform is None:
            logger.warning(f"[mcagent] 找不到 ops 平台实例 {adapter_id}，无法私聊发送审批码")
            return False
        session = MessageSession(
            platform_name=adapter_id,
            message_type=MessageType.FRIEND_MESSAGE,
            session_id=str(user_id),
        )
        try:
            await asyncio.wait_for(
                platform.send_by_session(session, MessageChain().message(text)),
                timeout=_OP_GROUP_SEND_TIMEOUT,
            )
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[mcagent] ops 私聊发送失败 adapter={adapter_id} error={sanitize_text(str(exc), 120)}")
            return False

    async def _send_ops_group(self, text: str) -> None:
        cfg = self.cfg
        if cfg is None:
            return
        group_id = cfg.bridge.ops_group_id
        if not group_id:
            if self.audit is not None:
                self.audit.write({"kind": "bridge.no_ops_group"})
            return
        for adapter_id in cfg.adapters.ops:
            platform = self.context.get_platform_inst(adapter_id)
            if platform is None:
                continue
            session = MessageSession(
                platform_name=adapter_id,
                message_type=MessageType.GROUP_MESSAGE,
                session_id=str(group_id),
            )
            await asyncio.wait_for(
                platform.send_by_session(session, MessageChain().message(text)),
                timeout=_OP_GROUP_SEND_TIMEOUT,
            )
            return
        raise RuntimeError("没有可用的 ops 平台实例")

    async def _send_mc_private_approval(self, pending, text: str) -> bool:
        if self.link is None or self.cfg is None or not self.link.is_connected():
            return False
        try:
            result = await self.link.request(
                "approval.prompt",
                {"request_id": pending.request_id, "text": text},
                timeout=float(self.cfg.link.request_timeout_seconds),
            )
            # 模组只把提示发给在线且已通过口令验证的服主；没人收到视为未送达。
            if isinstance(result, dict) and int(result.get("delivered", 0)) <= 0:
                return False
            return True
        except Exception:  # noqa: BLE001
            return False

    async def _notify_origin(self, umo: str, text: str) -> None:
        try:
            await self.context.send_message(umo, MessageChain().message(text))
        except Exception as exc:  # noqa: BLE001
            if self.audit is not None:
                self.audit.write({"kind": "notify.origin.failed", "error": sanitize_text(str(exc), 200)})

    async def _send_task_notification_qq(self, umo: str, text: str) -> bool:
        try:
            await self.context.send_message(umo, MessageChain().message(text))
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[mcagent] 任务通知 QQ 发送失败 umo={umo[:48]} error={sanitize_text(str(exc), 120)}")
            return False

    # ------------------------------------------------------------------ small AI
    async def _call_small_ai(self, system_prompt: str, user_prompt: str) -> str:
        cfg = self.cfg
        if cfg is None:
            raise RuntimeError("plugin not ready")
        provider = self.context.get_provider_by_id(cfg.small_ai.provider_id)
        if provider is None:
            raise RuntimeError("small AI provider not found")
        kwargs: dict[str, Any] = {"prompt": user_prompt, "system_prompt": system_prompt}
        if cfg.small_ai.model:
            kwargs["model"] = cfg.small_ai.model
        response = await provider.text_chat(**kwargs)
        return getattr(response, "completion_text", "") or ""

    # ------------------------------------------------------------------ MC link events
    async def _on_mc_event(self, event: str, data: dict) -> None:
        if self.cfg is None:
            return
        _note_link_gap_activity(self)
        if event == "chat":
            await self._handle_mc_chat(data)
            return
        if self.identity is not None:
            if event == "player.join":
                self.identity.on_player_join(str(data.get("player_name", "")))
            elif event == "player.leave":
                player_name = str(data.get("player_name", ""))
                self.identity.on_player_leave(player_name)
            elif event == "identity.bind":
                mc_name = str(data.get("mc_name", ""))
                outcome = self.identity.self_bind_from_mc(str(data.get("qq", "")), mc_name)
                if outcome.kind == "created" and self.privacy is not None:
                    owner = self.identity.owner_of(outcome.mc_name)
                    if owner is not None:
                        self.privacy.on_binding_changed(owner, still_bound=True)
                if self.audit is not None:
                    self.audit.write({
                        "kind": "identity.bind.mc",
                        "mc_name": outcome.mc_name or safe_mc_name(mc_name) or mc_name[:16],
                        "result": outcome.kind,
                    })
                await self._notify_mc_player(safe_mc_name(mc_name), mc_bind_reply(outcome))
            elif event == "privacy.grant" and self.privacy is not None:
                owner = (str(data.get("adapter_id", "")), str(data.get("user_id", "")))
                audience = Audience(str(data.get("audience_kind", "")), str(data.get("audience_id", "")))
                outcome = self.privacy.grant(
                    owner=owner,
                    item_ref=str(data.get("item_ref", "")),
                    audience=audience,
                    granter=owner,
                )
                if self.audit is not None:
                    self.audit.write({"kind": "privacy.grant", "ok": outcome.ok, "item_ref": str(data.get("item_ref", ""))[:64]})
        if event == "player.join":
            player_name = str(data.get("player_name", "") or "").strip()
            if player_name and not data.get("is_bot"):
                _activity_of(self).add(join_text(player_name))
        elif event == "player.leave":
            player_name = str(data.get("player_name", "") or "").strip()
            window_handler = getattr(self, "_mc_chat_window_on_leave", None)
            if callable(window_handler):
                window_handler(player_name)
            if player_name and not data.get("is_bot"):
                _activity_of(self).add(leave_text(player_name))
        elif event == "player.death":
            await _handle_player_death_event(self, data)
        if event == "admin.request":
            await self._handle_admin_request(data)
        elif event == "approval.reply":
            await self._handle_approval_reply(data)
        if self.audit is not None:
            self.audit.write({"kind": "mc.event", "event": event, "data": data})

    def _warn_mc_chat_once(self, key: str, message: str) -> None:
        if key in self._mc_chat_warned:
            return
        self._mc_chat_warned.add(key)
        logger.warning(f"[mcagent] {message}")

    def _mc_chat_admitted(self, player_name: str) -> bool:
        cfg = self.cfg
        if cfg is None or self.identity is None:
            return False
        if self.identity.admin_for_mc_actor(player_name) is not None:
            return True
        allowed = {p.lower() for p in cfg.mc_chat.allowed_players if p}
        return not allowed or player_name.lower() in allowed

    def _mc_chat_mentions(self, text: str) -> bool:
        cfg = self.cfg
        if cfg is None:
            return False
        names = [n.lower() for n in cfg.mc_chat.bot_names if n]
        if not names:
            return False
        lowered = text.lower()
        return any(name in lowered for name in names)

    def _mc_chat_window_seconds(self) -> float:
        cfg = self.cfg
        mc = getattr(cfg, "mc_chat", None) if cfg is not None else None
        try:
            value = float(getattr(mc, "conversation_window_seconds", 90) or 0)
        except (TypeError, ValueError):
            return 0.0
        return max(0.0, value)

    def _mc_chat_window_on_leave(self, player: str) -> None:
        now = time.monotonic()
        _mc_chat_window_expire(self, now)
        current = str(getattr(self, "_mc_chat_window_player", "") or "")
        if player and current and current.lower() == player.lower():
            _mc_chat_window_close(self, "leave", now)

    async def _handle_mc_chat(self, data: dict) -> None:
        cfg = self.cfg
        if cfg is None:
            return
        is_bot = bool(data.get("is_bot"))
        player = str(data.get("player_name", "") or "").strip()
        if not is_bot and player and not self._mc_chat_admitted(player):
            if self.audit is not None:
                self.audit.write(
                    {
                        "kind": "mc_chat.dropped",
                        "reason": "not_allowed",
                        "player": player[:16],
                        "in_window": False,
                    }
                )
            return
        if self.bridge is not None:
            await self.bridge.on_mc_chat(data)
        if self.conversation is not None:
            decision = await self.conversation.ingest(ConversationEvent.from_mc_chat(data))
            if self.audit is not None and decision.accepted:
                self.audit.write(
                    {
                        "kind": "conversation.event",
                        "reason": decision.reason,
                        "output": decision.output_target,
                        "experience": bool(decision.experience),
                        "participation": decision.participation,
                        "memory": decision.memory,
                    }
                )
        if is_bot or not player:
            return
        await self._enter_mc_chat_llm(data, player)

    async def _enter_mc_chat_llm(self, data: dict, player: str) -> None:
        cfg = self.cfg
        if cfg is None:
            return
        text = str(data.get("message", "") or "").strip()
        if not text:
            return
        mentioned = self._mc_chat_mentions(text)
        window = self._mc_chat_window_seconds()
        now = time.monotonic()
        _mc_chat_window_expire(self, now)
        current_player = str(getattr(self, "_mc_chat_window_player", "") or "")
        current_until = float(getattr(self, "_mc_chat_window_until", 0.0) or 0.0)
        in_window = bool(
            window > 0
            and player
            and current_player
            and current_player.lower() == player.lower()
            and now < current_until
        )
        if not mentioned and not in_window:
            _activity_of(self).add(chat_text(player, text))
            if self.audit is not None:
                self.audit.write(
                    {
                        "kind": "mc_chat.dropped",
                        "reason": "not_mentioned",
                        "player": player[:16],
                        "in_window": False,
                    }
                )
            return
        if mentioned:
            if window > 0:
                if current_player and current_player.lower() != player.lower():
                    _mc_chat_window_close(self, "switch", now)
                    action = "open"
                elif current_player and current_player.lower() == player.lower():
                    action = "renew"
                else:
                    action = "open"
                self._mc_chat_window_player = player
                self._mc_chat_window_until = now + window
                _mc_chat_window_audit(self, action, player, action, window)
            else:
                self._mc_chat_window_player = ""
                self._mc_chat_window_until = 0.0
        else:
            self._mc_chat_window_until = now + window
            _mc_chat_window_audit(self, "renew", player, "renew", window)
        followup = not mentioned
        if MC_PLATFORM_ID not in cfg.adapters.llm:
            self._warn_mc_chat_once(
                "not_in_llm",
                f"{MC_PLATFORM_ID} 不在 adapters.llm：MC 公屏消息入口不生效（QQ 对话不受影响）",
            )
            return
        if mc_platform.current_mc_platform() is None:
            self._warn_mc_chat_once(
                "platform_missing",
                f"AstrBot 中没有启用的 {MC_PLATFORM_ID} 平台实例：MC 公屏消息入口不生效（QQ 对话不受影响）",
            )
            return
        if self.skills is None:
            if self.audit is not None:
                self.audit.write(
                    {
                        "kind": "mc_chat.dropped",
                        "reason": "character_disabled",
                        "player": player[:16],
                        "in_window": bool(in_window),
                    }
                )
            return
        status = await self.skills.probe_status()
        state = connection_state(status) if isinstance(status, dict) else "unknown"
        woke = False
        if state == "manual_exit":
            result = await self.skills.come_online(requester=player)
            if not isinstance(result, dict) or not result.get("ok"):
                message = str(result.get("message") or "") if isinstance(result, dict) else ""
                logger.warning(
                    f"[mcagent] MC 公屏点名触发叫醒失败，消息未进入模型：player={player[:16]} {sanitize_text(message, 120)}"
                )
                if self.audit is not None:
                    self.audit.write(
                        {
                            "kind": "mc_chat.wake_failed",
                            "player": player[:16],
                            "message": sanitize_text(message, 120),
                            "in_window": bool(in_window),
                        }
                    )
                return
            state = "connected"
            woke = True
        if state != "connected":
            if self.audit is not None:
                self.audit.write(
                    {
                        "kind": "mc_chat.dropped",
                        "reason": f"character_{state}",
                        "player": player[:16],
                        "in_window": bool(in_window),
                    }
                )
            return
        session = getattr(self.link, "session", None) if self.link is not None else None
        server_key = str(
            getattr(session, "node_id", "") or data.get("server_id", "") or ""
        ).strip()
        server_name = str(getattr(session, "server_name", "") or "").strip() or server_key
        if self._mc_turn_active():
            self._spawn(
                self._publish_mc_chat_when_idle(
                    server_key=server_key,
                    server_name=server_name,
                    player=player,
                    text=text,
                    woke=woke,
                    followup=followup,
                    in_window=in_window,
                )
            )
            return
        self._begin_mc_turn()
        published = mc_platform.publish_mc_chat(
            server_id=server_key, server_name=server_name, player=player, text=text, followup=followup
        )
        if not published:
            self._end_mc_turn()
        if self.audit is not None:
            self.audit.write(
                {
                    "kind": "mc_chat.enter_llm",
                    "player": player[:16],
                    "published": bool(published),
                    "woke": woke,
                    "followup": followup,
                    "in_window": bool(in_window),
                }
            )

    async def _publish_mc_chat_when_idle(
        self,
        *,
        server_key: str,
        server_name: str,
        player: str,
        text: str,
        woke: bool,
        followup: bool = False,
        in_window: bool = False,
    ) -> None:
        deadline = time.monotonic() + MC_TURN_WAIT_TIMEOUT
        while self._mc_turn_active():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logger.warning("[mcagent] MC 公屏消息等待会话空闲超时，继续入队")
                self._end_mc_turn()
                break
            try:
                await asyncio.wait_for(self._mc_turn_idle.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                continue
        self._begin_mc_turn()
        published = mc_platform.publish_mc_chat(
            server_id=server_key, server_name=server_name, player=player, text=text, followup=followup
        )
        if not published:
            self._end_mc_turn()
        if self.audit is not None:
            self.audit.write(
                {
                    "kind": "mc_chat.enter_llm",
                    "player": player[:16],
                    "published": bool(published),
                    "woke": woke,
                    "followup": followup,
                    "in_window": bool(in_window),
                }
            )

    async def _deliver_mc_chat(self, text: str) -> str:
        if self.skills is None:
            raise RuntimeError("角色控制未启用")
        result = await self.skills.say(text)
        if self.audit is not None:
            self.audit.write({"kind": "mc_chat.reply", "result": sanitize_text(str(result), 80)})
        return str(result)

    async def _publish_task_notification_mc(self, **kwargs: Any) -> bool:
        """任务完成通知走角色公屏发言，不能注入成入站消息（那会变成假用户回合）。"""

        text = str(kwargs.get("text") or "").strip()
        if self.skills is None or not text:
            return False
        try:
            result = await self._deliver_mc_chat(text)
        except Exception:  # noqa: BLE001
            return False
        return result.startswith("已在游戏内发言")

    async def _wake_death_event(self, message: str) -> bool:
        """角色自己死亡时把死亡作为系统事件放进 MC 公屏会话唤醒模型。"""

        return await _wake_death_event(self, message)

    async def _wake_task_event_mc(self, task: dict[str, Any], text: str) -> bool:
        """任务做完/停下/失败时，把事件作为一条普通消息放进 MC 公屏会话唤醒模型。"""

        event_text = str(text or "").strip()
        if self.cfg is None or self.skills is None or not event_text:
            return False
        reason = await _mc_wake_unavailable_reason(self)
        if reason:
            _audit_wake(self, source="task", published=False, task=task, reason=reason)
            return False
        fallback = format_notification(task, str(task.get("notify_detail") or "")) or event_text
        record = {
            "source": "task",
            "text": event_text,
            "fallback": fallback,
            "task": dict(task or {}),
        }
        if _turn_active(self):
            _enqueue_pending_wake(self, record)
            _audit_wake(
                self,
                source="task",
                published=False,
                queued=True,
                task=task,
                reason="busy",
            )
            return True
        published = await _publish_mc_wake_event(self, event_text)
        if not published:
            _enqueue_pending_wake(
                self,
                {
                    **record,
                    "attempts": 1,
                    "retry_at": time.time() + WAKE_RETRY_SECONDS,
                    "last_error": "publish_failed",
                },
            )
        _audit_wake(
            self,
            source="task",
            published=published,
            task=task,
            reason="" if published else "publish_failed",
        )
        return published

    async def _notify_mc_player(self, player: str, text: str) -> None:
        """Private in-game reply for binding results; never broadcasts to public chat."""

        if self.link is None or self.cfg is None or not player or not text:
            return
        if not self.link.is_connected():
            return
        session = getattr(self.link, "session", None)
        capabilities = getattr(session, "capabilities", None)
        if not capabilities or not has_capability(list(capabilities), "player.message"):
            return  # old mod without player.message@1: binding already applied, no reply RPC
        try:
            await self.link.request(
                "player.message",
                {"player": player, "text": text},
                timeout=float(self.cfg.link.request_timeout_seconds),
            )
        except Exception as exc:  # noqa: BLE001
            if self.audit is not None:
                self.audit.write(
                    {"kind": "identity.bind.reply_failed", "player": player[:16], "error": sanitize_text(str(exc), 120)}
                )

    async def _handle_admin_request(self, data: dict) -> None:
        """M01/M02：模组侧 PlayerCommandGate 拦截的真人直输敏感命令，接入统一审批流。

        原命令已在模组侧取消（不重放）。事件里的 actor 是服务端玩家名，必须能在
        配置的管理员名单（mc_name/name）中解析，否则按 fail-closed 拒绝，绝不凭
        线缆里的名字直接授予 admin 角色。审批人始终是配置的服主。
        """

        if (
            self.cfg is None
            or self.identity is None
            or self.approval_flow is None
        ):
            return
        actor_name = str(data.get("actor", "")).strip()
        command = str(data.get("command", "")).strip()
        request_id = str(data.get("request_id", "")).strip()
        if not actor_name or not command:
            return
        admin = self.identity.admin_for_mc_actor(actor_name)
        if admin is None:
            if self.audit is not None:
                self.audit.write(
                    {
                        "kind": "admin.request.denied",
                        "request_id": request_id,
                        "actor": actor_name[:32],
                        "reason": "actor 不在配置的管理员名单中",
                    }
                )
            return
        actor = Actor(
            adapter_id="mc",
            user_id=actor_name,
            role="admin",
            name=admin.name or actor_name,
            mc_name=admin.mc_name or actor_name,
            mc_names=(admin.mc_name or actor_name,),
        )
        server_id = self.link.session.node_id if self.link is not None and self.link.session is not None else ""
        try:
            outcome = await self.approval_flow.request(
                actor,
                command,
                server_id=server_id,
                origin="mc_direct",
            )
        except Exception as exc:  # noqa: BLE001
            if self.audit is not None:
                self.audit.write(
                    {"kind": "admin.request.error", "request_id": request_id, "error": sanitize_text(str(exc), 160)}
                )
            return
        if outcome.action == "need_approval" and outcome.pending is not None:
            if self.audit is not None:
                self.audit.write({"kind": "admin.request.linked", "request_id": request_id, "approval_id": outcome.pending.request_id})
        elif outcome.action != "execute" and self.audit is not None:
            self.audit.write(
                {"kind": "admin.request.denied", "request_id": request_id, "actor": actor_name, "reason": outcome.reason}
            )
        # execute 分支不重放原输入：模组侧已取消，放行类命令走原生命令路径

    async def _handle_approval_reply(self, data: dict) -> None:
        """M03：服主在 MC 内 /mc approve|reject 的私有事件，进入同一审批记录。"""

        if self.approval_flow is None or self.cfg is None or self.identity is None:
            return
        request_id = str(data.get("request_id", "")).strip()
        decision = str(data.get("decision", "")).strip()
        actor_name = str(data.get("actor", "")).strip()
        if not request_id or not actor_name:
            return
        # 事件 actor 是服务端玩家名；只有配置的服主本人可以决定，其他人不进入状态机。
        canonical = self.identity.canonical_admin_name(actor_name)
        if not canonical or not self.identity.is_owner(actor_name):
            if self.audit is not None:
                self.audit.write(
                    {
                        "kind": "approval.reply.mc",
                        "request_id": request_id,
                        "actor": actor_name[:32],
                        "result": "not_admin",
                    }
                )
            return
        await self.approval_flow.decide_mc(request_id, decision, canonical)

    # ------------------------------------------------------------------ identity helpers
    @staticmethod
    def _candidate_user_ids(event: AstrMessageEvent) -> list[str]:
        """Collect stable user-id candidates for an event.

        ``astrbot_plugin_unified_id`` may rewrite ``sender.user_id`` to a unified
        uid (kept as ``raw_sender`` in the ``unified_id`` extra); for private
        chats the UMO session id is the raw openid. Trying every candidate keeps
        admin/mapping lookups working regardless of which plugins are active.
        Order: raw_sender (most stable) -> sender_id -> private UMO session -> uid.
        """
        candidates: list[str] = []

        def add(value: Any) -> None:
            text = str(value or "").strip()
            if text and text not in candidates:
                candidates.append(text)

        extra: Any = None
        try:
            extra = event.get_extra("unified_id")
        except Exception:  # noqa: BLE001
            extra = None
        if isinstance(extra, dict):
            add(extra.get("raw_sender"))
        add(event.get_sender_id())
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        parts = umo.split(":")
        if len(parts) >= 3 and parts[1] == "FriendMessage":
            add(parts[-1])
        if isinstance(extra, dict):
            add(extra.get("uid"))
        return candidates

    @staticmethod
    def _candidate_unified_uid(event: AstrMessageEvent) -> str:
        try:
            extra = event.get_extra("unified_id")
        except Exception:  # noqa: BLE001
            extra = None
        if isinstance(extra, dict):
            return str(extra.get("uid") or "").strip()
        return ""

    @staticmethod
    def _task_origin(event: AstrMessageEvent) -> tuple[str, str]:
        adapter_id = str(event.get_platform_id() or "")
        if adapter_id == MC_PLATFORM_ID:
            try:
                if event.get_extra("mcagent_event_wake"):
                    return "mc_event", ""
            except Exception:  # noqa: BLE001
                pass
            return "mc", ""
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        if umo:
            return "qq", umo
        return "", ""

    def _resolve_actor(self, event: AstrMessageEvent) -> Actor:
        assert self.identity is not None
        adapter_id = event.get_platform_id()
        if adapter_id == MC_PLATFORM_ID:
            player = str(event.get_sender_id() or event.get_sender_name() or "").strip()
            return self.identity.resolve_mc_chat(adapter_id, player)
        return self.identity.resolve_any(
            event.get_platform_id(),
            self._candidate_user_ids(event),
            event.get_sender_name() or "",
            unified_uid=self._candidate_unified_uid(event),
        )

    def _authorize_tool(self, event: AstrMessageEvent, *, admin_only: bool = False) -> tuple[Actor | None, str]:
        if self.cfg is None or self.router is None or self.identity is None:
            return None, "MC Agent 未启动：配置无效"
        if not self.cfg.features.tools:
            return None, "MC Agent 工具已关闭"
        adapter_id = event.get_platform_id()
        if not self.router.is_llm(adapter_id):
            return None, "拒绝：该会话不属于 LLM 适配器，不能调用 MC 工具"
        actor = self._resolve_actor(event)
        if actor.role == "unmapped":
            return None, "拒绝：未识别的用户身份"
        if admin_only and actor.role != "admin":
            return None, "拒绝：只有管理员可以执行该操作"
        return actor, ""

    # ------------------------------------------------------------------ command execution
    async def _run_command(
        self, canonical: str, actor: Actor, proof: dict | None = None, idempotency_key: str = ""
    ) -> str:
        assert self.cfg is not None and self.link is not None and self.audit is not None
        if not self.link.is_connected():
            return "失败：Minecraft 服务器未连接"
        params: dict[str, Any] = {
            "command": canonical,
            "idempotency_key": idempotency_key or uuid.uuid4().hex,
            "actor": actor.to_dict(),
        }
        if proof:
            params["approval_proof"] = proof
        try:
            result = await self.link.request(
                "command.exec", params, timeout=float(self.cfg.link.request_timeout_seconds)
            )
        except LinkNotConnected:
            return "失败：Minecraft 服务器未连接"
        except LinkTimeout:
            return "结果未知：请求超时，写操作不会自动重试，请先在游戏内确认结果"
        except LinkRemoteError as exc:
            return f"失败：{_clean(exc.message, 200)}"
        except Exception as exc:  # noqa: BLE001
            return f"失败：{sanitize_text(str(exc), 120)}"
        self.audit.write(
            {
                "kind": "command.result",
                "actor": actor.to_dict(),
                "command": canonical,
                "result": _clean(str(result), 500),
            }
        )
        return _format_command_result(result)

    # ------------------------------------------------------------------ admin diagnostics
    @staticmethod
    def _is_admin_command(text: str) -> bool:
        return is_admin_command(text)

    async def _handle_admin_command(self, actor: Actor, text: str, adapter_id: str) -> str:
        """Read-only operator diagnostics on the ops/LLM adapter.

        Mutating legacy subcommands (``/mcagent map``, ``/mcagent pending``) were
        removed: bindings go through the G02c/G02d self-bind paths only.
        """

        assert self.cfg is not None and self.identity is not None and self.link is not None
        if actor.role != "admin":
            return "只有管理员可以使用 /mcagent 指令"
        parts = (text or "").strip().split()
        args = parts[1:]
        sub = args[0].lower() if args else "help"
        if sub == "status":
            info = self.link.status()
            lines = [
                f"连接：{'在线' if info.get('connected') else '未连接'}",
                f"{'目标' if info.get('mode') == 'client' else '监听'}：{info.get('endpoint') or info.get('listening', '')}",
            ]
            if info.get("connected"):
                lines.extend(
                    [
                        f"节点：{info.get('node_id', '')}（{info.get('server_name', '')}）",
                        f"MC：{info.get('mc_version', '')} / 模组：{info.get('mod_version', '')}",
                        f"能力：{', '.join(info.get('capabilities') or []) or '无'}",
                    ]
                )
            lines.append(f"适配器：llm={self.cfg.adapters.llm} ops={self.cfg.adapters.ops}")
            lines.append(f"映射 {len(self.identity.mapping_list())} 条，待映射 {len(self.identity.pending_list())} 条")
            lines.append(f"审批人：{self.cfg.owner_name or '未配置（审批 fail-closed）'}")
            return "\n".join(lines)
        if sub == "players":
            if not self.link.is_connected():
                return "服务器未连接"
            try:
                result = await self.link.request("players.list", {}, timeout=float(self.cfg.link.request_timeout_seconds))
            except LinkTimeout:
                return "查询玩家列表超时"
            except LinkRemoteError as exc:
                return f"查询失败：{_clean(exc.message, 200)}"
            except Exception as exc:  # noqa: BLE001
                return f"查询失败：{sanitize_text(str(exc), 120)}"
            players = result.get("players", []) if isinstance(result, dict) else result
            if not players:
                return "当前没有玩家在线"
            lines = []
            for p in players:
                if isinstance(p, dict):
                    name = str(p.get("name", ""))
                    flags = []
                    if p.get("is_bot"):
                        flags.append("你的角色")
                    if p.get("ping") is not None:
                        flags.append(f"ping={p.get('ping')}")
                    lines.append(f"- {name}" + (f"（{'，'.join(flags)}）" if flags else ""))
            return "在线玩家：\n" + "\n".join(lines)
        return (
            "MC Agent 只读诊断指令：\n"
            "/mcagent status — 连接、分流与审批人配置\n"
            "/mcagent players — 在线玩家\n"
            "绑定请使用 QQ 群 /mc bind <MC名> 或游戏内 /mc bind <QQ号>。"
        )

    # ------------------------------------------------------------------ character wake (deterministic, no model decision)
    @filter.custom_filter(CharacterWakeFilter, priority=90000)
    async def on_character_wake(self, event: AstrMessageEvent):
        """角色处于主动下线休息时，被 QQ 唤醒消息叫醒：确定性重新上线，不拦截本轮消息。

        只做只读状态判定；不在 manual_exit 时零动作。成功/失败事实写入 event extra，
        由 on_llm_request 注入一行事实，让模型自然、如实回应。
        """
        if self.cfg is None or self.router is None or self.skills is None:
            return
        try:
            adapter_id = event.get_platform_id()
            if adapter_id == MC_PLATFORM_ID:
                return  # MC 公屏入口已在消息进入模型前确定性叫醒
            if not self.router.is_llm(adapter_id):
                return
            status = await self.skills.probe_status()
            if not isinstance(status, dict) or connection_state(status) != "manual_exit":
                return
            actor = self._resolve_actor(event)
            result = await self.skills.come_online(
                requester=str(actor.user_id or event.get_sender_id() or "")
            )
            event.set_extra("mcagent_wake", result)
        except Exception:  # noqa: BLE001
            logger.exception("[mcagent] 叫醒角色失败")

    # ------------------------------------------------------------------ ops traffic (approval/admin only; other messages still reach LLM)
    @filter.custom_filter(OpsTrafficFilter, priority=100000)
    async def on_ops_traffic(self, event: AstrMessageEvent):
        replies: list[str] = []
        consumed = False
        try:
            if self.cfg is None or self.router is None or self.identity is None:
                return
            adapter_id = event.get_platform_id()
            if self.router.classify(adapter_id) != "ops":
                return
            text = (event.get_message_str() or "").strip()
            if not text:
                return
            user_id = str(event.get_sender_id() or "")
            nickname = event.get_sender_name() or ""
            candidates = self._candidate_user_ids(event)
            unified_uid = self._candidate_unified_uid(event)
            actor = self.identity.resolve_any(adapter_id, candidates, nickname, unified_uid=unified_uid)
            canonical_user_id = actor.user_id or user_id
            is_admin = actor.role == "admin"

            if event.is_private_chat():
                route = ops_private_route(
                    text, is_admin=is_admin, code_length=self.cfg.approval.code_length
                )
                if route == "admin_command":
                    consumed = True
                    replies.append(await self._handle_admin_command(actor, text, adapter_id))
                elif route == "approval":
                    assert self.approval_flow is not None
                    # pending.admin_identity is the admin's configured ops identity; use it
                    # for verification even if unified_id rewrote the event's sender id.
                    verify_uid = canonical_user_id
                    ops_identity = self.identity.ops_identity(actor.name)
                    if ops_identity is not None and ops_identity[0] == adapter_id:
                        verify_uid = ops_identity[1]
                    outcome = await self.approval_flow.decide_qq(
                        adapter_id,
                        verify_uid,
                        text,
                        actor.name,
                        actor=actor.to_dict(),
                    )
                    if outcome.result.kind != "no_pending":
                        consumed = True
                        if outcome.execution_text:
                            replies.append(outcome.execution_text)
                        else:
                            replies.append(outcome.result.message)
                # route == "pass": not ops traffic — leave the event alone so the normal
                # LLM chat pipeline still answers on this adapter.
                return

            group_id = str(event.get_group_id() or "")
            # 群内 ops 流量必须先命中指定群；未配置或不在指定群时一律不消费、不授权。
            if not in_designated_group(group_id, self.cfg.bridge.ops_group_id):
                return
            route = ops_group_route(
                text, is_admin=is_admin, trigger=self.cfg.bridge.qq_trigger_prefix
            )
            if route == "admin_command":
                consumed = True
                replies.append(await self._handle_admin_command(actor, text, adapter_id))
                return
            if route == "bind":
                consumed = True
                reply = handle_qq_bind(
                    self.identity,
                    adapter_id,
                    canonical_user_id,
                    text,
                    self.privacy,
                    candidates=candidates,
                    unified_uid=unified_uid,
                )
                if reply:
                    replies.append(reply)
                return
            if route == "bridge":
                consumed = True
                if not self.cfg.features.bridge or self.bridge is None:
                    return

                async def _reply(message: str) -> None:
                    replies.append(message)

                message_id = ""
                try:
                    message_id = str(getattr(getattr(event, "message_obj", None), "message_id", "") or "")
                except Exception:  # noqa: BLE001
                    message_id = ""
                await self.bridge.handle_qq_group_message(
                    adapter_id, canonical_user_id, nickname, text, reply=_reply, message_id=message_id
                )
                return
            # route == "pass": ordinary group chat keeps reaching the LLM (mono).
        except Exception:  # noqa: BLE001
            logger.exception("[mcagent] ops 消息处理出错")
        finally:
            # Only messages this plugin actually handled (approval/admin/bind/bridge)
            # are consumed; everything else must keep flowing to the normal pipeline.
            if consumed:
                event.stop_event()
        for reply in replies:
            yield event.plain_result(reply)

    # ------------------------------------------------------------------ admin command on LLM adapters
    @filter.command("mcagent")
    async def on_mcagent_command(self, event: AstrMessageEvent):
        if self.cfg is None or self.router is None or self.identity is None:
            return
        adapter_id = event.get_platform_id()
        if not self.router.is_llm(adapter_id):
            event.stop_event()
            return
        actor = self._resolve_actor(event)
        if actor.role != "admin":
            configured = [
                (ident["adapter_id"], ident["user_id"])
                for admin in (self.cfg.admins if self.cfg else [])
                for ident in admin.identities
            ]
            logger.warning(
                f"[mcagent] 拒绝 /mcagent：adapter_id={adapter_id!r} sender_id={actor.user_id!r} "
                f"sender_name={actor.name!r} role={actor.role} "
                f"umo={getattr(event, 'unified_msg_origin', '')!r} 已配置管理员身份={configured}"
            )
        reply = await self._handle_admin_command(actor, event.get_message_str() or "", adapter_id)
        event.stop_event()
        yield event.plain_result(reply)

    # ------------------------------------------------------------------ session context for the model
    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        """在请求 LLM 前追加当前会话事实：私聊/群聊、对方是谁、审批验证码是否就在本会话、MC 角色归属；
        并按角色/能力/开关裁剪本轮暴露给模型的 MC 工具（非管理员看不到命令执行，无角色控制时看不到 mc_character）。"""
        try:
            if self.cfg is None or self.router is None or self.identity is None:
                return
            adapter_id = event.get_platform_id()
            if not self.router.is_llm(adapter_id):
                return
            actor = self._resolve_actor(event)
            sender_name = str(event.get_sender_name() or "")
            actor_name = actor.name if actor.role == "admin" and actor.name else (actor.name or sender_name)
            autonomy_turn = MCAgentPlugin._autonomy_turn_id(event)
            focus_kind = MCAgentPlugin._focus_turn_kind(self, event, autonomy_turn)
            is_mc_chat = adapter_id == MC_PLATFORM_ID and not autonomy_turn
            mc_server = str(event.get_extra("mcagent_mc_server", "") or "")
            if autonomy_turn and not mc_server:
                mc_server = self._mc_server()[1]
            caller_mc_name = ""
            caller_position = ""
            snapshot = ""
            activity_text = ""
            mc_chat_event = ""
            mc_chat_followup = False
            if is_mc_chat:
                try:
                    raw_event = event.get_extra("mcagent_mc_event")
                    if isinstance(raw_event, str):
                        mc_chat_event = raw_event.strip()
                    mc_chat_followup = bool(event.get_extra("mcagent_mc_followup"))
                except Exception:  # noqa: BLE001
                    mc_chat_event = ""
                    mc_chat_followup = False
            if not autonomy_turn and getattr(actor, "mc_names", None):
                timeout = min(
                    float(getattr(getattr(self.cfg, "link", None), "request_timeout_seconds", 5.0)), 2.0
                )
                for mc_name in list(actor.mc_names or []):
                    detail = await _lookup_player_detail(
                        getattr(self, "link", None), str(mc_name), timeout=timeout
                    )
                    position_text = format_position((detail or {}).get("position"))
                    if position_text:
                        caller_mc_name = str(mc_name)
                        caller_position = position_text
                        break
            if is_mc_chat:
                _note_link_gap_activity(self)
                activity_text = _activity_of(self).render(drain=True)
            tools_on = bool(getattr(self.cfg.features, "tools", False))
            character_status: dict[str, Any] | None = None
            character_probed = False
            if not autonomy_turn and self.skills is not None and tools_on:
                character_status, character_probed = await _probe_character_for_tools(self.skills)
            if not autonomy_turn:
                if (self.skills is not None and tools_on) or activity_text:
                    snapshot_kwargs: dict[str, Any] = {}
                    if self.skills is not None and tools_on and character_probed:
                        snapshot_kwargs = {"status": character_status, "status_loaded": True}
                    snapshot = await collect_snapshot(
                        skills=self.skills if tools_on else None,
                        tasks=getattr(self, "tasks", None) if tools_on else None,
                        goals=getattr(self, "goals", None) if tools_on else None,
                        activity=activity_text,
                        config=self.cfg,
                        **snapshot_kwargs,
                    )
            note = build_llm_context(
                is_private=bool(event.is_private_chat()),
                group_id=str(event.get_group_id() or ""),
                adapter_id=str(adapter_id or ""),
                sender_name=sender_name,
                actor_name=actor_name,
                actor_role=actor.role,
                owner_name=self.cfg.owner_name,
                approval_enabled=bool(self.cfg.features.approval),
                embodiment_enabled=bool(self.skills is not None and self.cfg.features.tools),
                mc_chat=is_mc_chat,
                mc_chat_followup=mc_chat_followup,
                mc_chat_event=mc_chat_event,
                mc_server=mc_server,
                autonomy=bool(autonomy_turn),
                caller_mc_name=caller_mc_name,
                caller_position=caller_position,
                snapshot=snapshot,
            )
            wake_note = build_wake_note(event.get_extra("mcagent_wake"))
            if wake_note:
                note = f"{note}\n{wake_note}"
            req.system_prompt = (req.system_prompt or "") + "\n\n" + note
            focus_mgr = getattr(self, "focus", None)
            if focus_kind and focus_mgr is not None:
                focus = focus_mgr.active()
                if focus_kind == "wake" and focus is not None:
                    marked = bool(getattr(event, "_mcagent_focus_marked", False))
                    try:
                        marked = marked or bool(event.get_extra("mcagent_focus_turn"))
                    except Exception:  # noqa: BLE001
                        pass
                    if not marked:
                        try:
                            event.set_extra("mcagent_focus_turn", True)
                        except Exception:  # noqa: BLE001
                            pass
                        try:
                            event._mcagent_focus_marked = True
                        except Exception:  # noqa: BLE001
                            pass
                        MCAgentPlugin._quiet_tool_status(self, event)
                        if not autonomy_turn:
                            self._focus_acted_turn = False
                            limit_hit = focus_mgr.pause_if_limit_reached()
                            if limit_hit is not None:
                                self._autonomy_audit(
                                    {
                                        "kind": "focus.limit_paused",
                                        "reason": sanitize_text(str(limit_hit.get("reason") or ""), 120),
                                    }
                                )
                                try:
                                    await MCAgentPlugin._focus_speak(
                                        self, str(limit_hit.get("reminder") or "")
                                    )
                                except Exception:  # noqa: BLE001
                                    pass
                                focus = None
                            else:
                                focus_mgr.record_turn()
                                focus = focus_mgr.current() or focus
                if focus is not None:
                    limit = int(
                        getattr(getattr(self.cfg, "autonomy", None), "focus_failure_limit", 0) or 0
                    )
                    block = build_focus_block(
                        focus,
                        wake_turn=focus_kind == "wake",
                        failure_limit=limit,
                        allowed_tasks=(
                            getattr(getattr(self.cfg, "autonomy", None), "allowed_tasks", ()) or ()
                        ),
                        autonomy_turn=bool(autonomy_turn),
                    )
                    _append_temp_block(req, block)
            func_tool = getattr(req, "func_tool", None)
            if func_tool is not None:
                focus_turn = focus_kind == "wake"
                if autonomy_turn or not self.cfg.features.tools:
                    keep = set()
                    if autonomy_turn and focus_turn and self.cfg.features.tools:
                        keep = {_TELL_TOOL_NAME, _FOCUS_END_TOOL_NAME, *_FOCUS_OBSERVE_TOOL_NAMES}
                    for name in _ALL_TOOL_NAMES:
                        if name not in keep:
                            func_tool.remove_tool(name)
                else:
                    keep = set(_ALL_TOOL_NAMES)
                    if self.skills is None:
                        keep &= set(_READONLY_TOOL_NAMES)
                    else:
                        online = _link_connected_for_tools(self) and (
                            not character_probed
                            or (
                                isinstance(character_status, dict)
                                and connection_state(character_status) == "connected"
                            )
                        )
                        if not online:
                            keep &= set(_STATUS_WAKE_TOOL_NAMES)
                    if actor.role != "admin":
                        keep.discard("mc_command_exec")
                    if not focus_turn:
                        keep.discard(_TELL_TOOL_NAME)
                    if not focus_kind:
                        keep.discard(_FOCUS_END_TOOL_NAME)
                    for name in _ALL_TOOL_NAMES:
                        if name not in keep:
                            func_tool.remove_tool(name)
            if self.conversation is not None:
                if adapter_id == MC_PLATFORM_ID:
                    policy = self.conversation.recall_for(KIND_MC_PUBLIC)
                elif event.is_private_chat():
                    policy = self.conversation.recall_for(
                        KIND_QQ_PRIVATE,
                        adapter_id=str(adapter_id or ""),
                        user_id=str(actor.user_id or event.get_sender_id() or ""),
                    )
                else:
                    policy = self.conversation.recall_for(
                        KIND_QQ_GROUP,
                        adapter_id=str(adapter_id or ""),
                        group_id=str(event.get_group_id() or ""),
                    )
                if not policy.allow_private:
                    stripped = apply_recall_policy(req, policy)
                    if stripped and self.audit is not None:
                        self.audit.write(
                            {
                                "kind": "conversation.recall_disabled",
                                "reason": policy.reason,
                                "stripped": stripped,
                            }
                        )
        except Exception:  # noqa: BLE001
            logger.exception("[mcagent] 注入会话上下文失败")

    # ------------------------------------------------------------------ LLM tools
    @filter.llm_tool(name="mc_status")
    async def mc_status(self, event: AstrMessageEvent, what: str = "overview", player: str = "") -> str:
        """查看 Minecraft 服务器与角色状态（只读查询，默认概况）。

        默认 what=overview 一次返回服务器状态、在线玩家名单（带在线玩家位置，标出你自己的角色）和你的角色状态（若已启用角色控制）。
        单项可用 what：server / players / player（配 player 参数）/ character。
        player 留空或填“我/自己/本人”表示当前在线的绑定角色；普通成员只能查询自己绑定的玩家。

        Args:
            what(string): 查询项：overview（默认）/ server / players / player / character
            player(string): what=player 时的玩家 MC 名；留空或填“我/自己/本人”表示当前在线绑定角色
        """
        actor, err = self._authorize_tool(event)
        if actor is None:
            return err
        key = str(what or "overview").strip().lower()
        key = _STATUS_QUERY_ALIASES.get(key, key)
        if key not in _STATUS_QUERY_NAMES:
            return "拒绝：未知查询类型（可用：overview / server / players / player / character）"
        if key == "server":
            return await self._query_server_status(event, actor)
        if key == "players":
            return await self._query_players_list(event, actor)
        if key == "player":
            return await self._query_player_detail(event, actor, player)
        if key == "character":
            return await self._query_character_status(event, actor)
        sections = [f"【服务器】\n{await self._query_server_status(event, actor)}"]
        if self.link is not None and self.link.is_connected():
            sections.append(f"【在线玩家】\n{await self._query_players_list(event, actor)}")
        else:
            sections.append("【在线玩家】\n服务器未连接，在线名单未知")
        if self.skills is not None:
            sections.append(f"【你的角色】\n{await self._query_character_status(event, actor)}")
        else:
            sections.append("【你的角色】\n角色控制未启用")
        return _clean("\n".join(sections))

    async def _query_server_status(self, _event: AstrMessageEvent, _actor: Actor) -> str:
        if self.link is None or self.cfg is None or not self.link.is_connected():
            return "服务器未连接"
        try:
            result = await self.link.request("status.get", {}, timeout=float(self.cfg.link.request_timeout_seconds))
        except LinkTimeout:
            return "查询超时，服务器状态未知"
        except LinkRemoteError as exc:
            return f"查询失败：{_clean(exc.message, 200)}"
        except Exception as exc:  # noqa: BLE001
            return f"查询失败：{sanitize_text(str(exc), 120)}"
        return _clean(format_status_for_llm(result))

    async def _query_players_list(self, _event: AstrMessageEvent, _actor: Actor) -> str:
        if self.link is None or self.cfg is None or not self.link.is_connected():
            return "服务器未连接"
        try:
            result = await self.link.request("players.list", {}, timeout=float(self.cfg.link.request_timeout_seconds))
        except LinkTimeout:
            return "查询超时，玩家列表未知"
        except LinkRemoteError as exc:
            return f"查询失败：{_clean(exc.message, 200)}"
        except Exception as exc:  # noqa: BLE001
            return f"查询失败：{sanitize_text(str(exc), 120)}"
        players = result.get("players") if isinstance(result, dict) else None
        if isinstance(players, list) and players:
            timeout = min(float(self.cfg.link.request_timeout_seconds), 2.0)

            async def _fill_position(player: Any) -> None:
                if not isinstance(player, dict) or player.get("position") is not None:
                    return
                name = str(player.get("name") or "").strip()
                if not name:
                    return
                detail = await _lookup_player_detail(self.link, name, timeout)
                position = detail.get("position") if isinstance(detail, dict) else None
                if isinstance(position, dict):
                    player["position"] = position

            await asyncio.gather(*(_fill_position(p) for p in players))
        return _clean(format_players_for_llm(result))

    async def _query_player_detail(self, _event: AstrMessageEvent, actor: Actor, player: str = "") -> str:
        target = (player or "").strip()
        if not target or target.lower() in {"我", "自己", "本人", "me", "self"}:
            assert self.identity is not None
            selection = self.identity.select_for_names(actor.mc_names)
            if selection.kind != "online" or not selection.mc_name:
                return "无法确定你当前在线的绑定角色（未绑定、全部离线或同时在线）"
            target = selection.mc_name
        if actor.role != "admin":
            allowed = {n.lower() for n in actor.mc_names if n}
            if target.lower() not in allowed:
                return "拒绝：普通成员只能查询自己绑定的玩家信息"
        if self.link is None or self.cfg is None or not self.link.is_connected():
            return "服务器未连接"
        try:
            result = await self.link.request(
                "player.get", {"player": target}, timeout=float(self.cfg.link.request_timeout_seconds)
            )
        except LinkTimeout:
            return "查询超时，玩家信息未知"
        except LinkRemoteError as exc:
            return f"查询失败：{_clean(exc.message, 200)}"
        except Exception as exc:  # noqa: BLE001
            return f"查询失败：{sanitize_text(str(exc), 120)}"
        return _clean(format_player_for_llm(result))

    async def _query_character_status(self, _event: AstrMessageEvent, _actor: Actor) -> str:
        if self.skills is None:
            return "角色控制未启用"
        return _clean(await self.skills.status())

    @filter.llm_tool(name="mc_character")
    async def mc_character(self, event: AstrMessageEvent, action: str = "", args: Any = None) -> str:
        """控制你自己在游戏里的 MC 角色（mono 的化身）：用 action 选动作，args 传参数 JSON 对象（无参数可省略或 {}）。

        action 与 args：
        status / inventory / sort_inventory / flee / stop：无参数（status 查是否在线、坐标、生命、饥饿、移动）。
        say: {"text":"要说的话"}（用角色身份在游戏公屏发言）。
        go: {"x":数字,"y":数字,"z":数字,"range_radius":1,"sneak":false}（自动寻路到坐标附近，不挖不放不传送）。
        turn / interact: {"x":数字,"y":数字,"z":数字}（turn 只转向；interact 仅操作已授权门/按钮/拉杆）。
        swim: {"x":数字,"y":数字,"z":数字,"timeout_ms":0}（脚本游过水面）。
        shield: {"hold_ms":1200}（举盾格挡后放下）；equip: {"item":"物品ID","destination":"hand"}（hand/head/torso/legs/feet/offhand）。
        toss: {"item":"物品ID","count":1}（仅对方明确要求时）；eat: {"item":"食物ID"}（可省略 item）；follow: {"player":"在线玩家名"}。
        commission: {"place":"已登记地点名"}（绕障、开授权门、到达停留，游戏和 QQ 各报一次，不要重复调用）。
        offline: {"reason":"可选原因"}（主动下线休息；有未完成任务或正在移动时拒绝；之后可再主动 online，QQ 呼叫也会由程序叫醒上线）。
        online: 无参数（休息够了主动重新上线；仅对主动下线状态有效，已在线会直接说明；意外断线不接管；最多等 15 秒确认连接）。
        task_catalog: 无参数（查看已注册任务名、用途与语义参数，以及可用组合模板；只显示已实现且已启用的任务）。
        task_submit: {"task":"已注册任务名","params":{...},"task_id":"可选编号"}（提交复杂任务；params 只填区域/地点/物品等语义参数，region/place 可填已登记名称或坐标，禁止逐块坐标列表）。
        task_status: {"task_id":"可选编号"}（查看当前/指定根任务状态与后端运行状态、进度、原因）。
        task_cancel: {"task_id":"可选编号"}（叫停当前/指定任务并通知后端取消；已停止任务不会自动恢复）。
        focus_status: 无参数（查看长期目标、状态、轮数、最近笔记与暂停原因；需专注模式启用）。
        focus_set: {"goal":"长期目标原文","max_turns":20,"max_minutes":120}（设置长期目标；同一时刻只有一个未结束目标，上限可省略用配置默认）。
        focus_pause: {"reason":"可选原因"}（暂停长期目标）。
        focus_resume: 无参数（恢复已暂停的长期目标，轮数、时长与连续失败次数重新计算）。
        focus_stop: {"reason":"可选原因"}（叫停长期目标，不再自动推进，也不补发提醒）。

        一次只能一个改变世界的任务；会等待的动作超时后不要重发，先用 status 核对；未授权或缺少条件会被拒绝，做不到时如实说明。

        Args:
            action(string): 动作名：status / inventory / sort_inventory / say / go / turn / swim / shield / commission / equip / toss / eat / interact / follow / flee / stop / offline / online / task_catalog / task_submit / task_status / task_cancel / focus_set / focus_status / focus_pause / focus_resume / focus_stop
            args(object): 动作参数 JSON 对象（如 {"x":10,"y":111,"z":0}），无参数可省略或 {}
        """
        actor, err = self._authorize_tool(event)
        if actor is None:
            return err
        if self.skills is None:
            return "角色控制未启用"
        act = str(action or "").strip().lower()
        act = _CHARACTER_ACTION_ALIASES.get(act, act)
        if not act:
            return _clean(f"拒绝：缺少 action（可用：{' / '.join(_CHARACTER_ACTION_NAMES)}）")
        if act not in _CHARACTER_ACTION_NAMES:
            return _clean(f"拒绝：未知 action {action!r}（可用：{' / '.join(_CHARACTER_ACTION_NAMES)}）")
        data, parse_err = _parse_tool_args(args)
        if parse_err:
            return parse_err
        requester = str(actor.user_id or event.get_sender_id() or "")
        try:
            return await self._run_character_action(event, actor, requester, act, data)
        except Exception as exc:  # noqa: BLE001
            return _clean(f"角色动作执行失败：{sanitize_text(str(exc), 120)}")

    async def _run_character_action(
        self,
        event: AstrMessageEvent,
        actor: Actor,
        requester: str,
        act: str,
        data: dict[str, Any],
    ) -> str:
        assert self.skills is not None
        if act in {"status", "inventory", "sort_inventory", "flee", "stop", "task_catalog"}:
            kerr = _check_tool_arg_keys(data, ())
            if kerr:
                return kerr
        if act == "status":
            return await self._query_character_status(event, actor)
        if act == "inventory":
            return _clean(await self.skills.inventory())
        if act == "sort_inventory":
            return _clean(await self.skills.sort_inventory())
        if act == "flee":
            return _clean(await self.skills.flee())
        if act == "stop":
            out = _clean(self.skills.stop())
            pending = getattr(self, "_last_stop_task", None)
            self._last_stop_task = None
            if pending is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(pending), timeout=5.0)
                except Exception:  # noqa: BLE001
                    out += "（停止信号可能仍在发送，请用角色状态核对）"
            return out
        if act == "task_catalog":
            return _clean(await self.skills.task_catalog())
        if act == "task_submit":
            kerr = _check_tool_arg_keys(data, ("task", "params", "task_id"))
            if kerr:
                return kerr
            task_name, err = _tool_str_arg(data, "task", required=True)
            if err:
                return err
            params = data.get("params")
            if params is None:
                params = {}
            if not isinstance(params, dict):
                return "拒绝：参数 params 必须是 JSON 对象"
            task_id, err = _tool_str_arg(data, "task_id", required=False, default="")
            if err:
                return err
            origin_kind, origin_ref = self._task_origin(event)
            out = _clean(
                await self.skills.submit_task(
                    task_name, params, task_id=task_id or None, requester=requester,
                    origin_kind=origin_kind, origin_ref=origin_ref,
                )
            )
            ok, _neutral, _detail = _autonomy_result_state(out)
            if ok:
                self._focus_acted_turn = True
            return out
        if act == "task_status":
            kerr = _check_tool_arg_keys(data, ("task_id",))
            if kerr:
                return kerr
            task_id, err = _tool_str_arg(data, "task_id", required=False, default="")
            if err:
                return err
            return _clean(await self.skills.task_status(task_id or None))
        if act in {"focus_set", "focus_status", "focus_pause", "focus_resume", "focus_stop"}:
            return await self._run_focus_action(act, data)
        if act == "task_cancel":
            kerr = _check_tool_arg_keys(data, ("task_id",))
            if kerr:
                return kerr
            task_id, err = _tool_str_arg(data, "task_id", required=False, default="")
            if err:
                return err
            out = _clean(self.skills.stop(task_id or None))
            pending = getattr(self, "_last_stop_task", None)
            self._last_stop_task = None
            if pending is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(pending), timeout=5.0)
                except Exception:  # noqa: BLE001
                    out += "（取消信号可能仍在发送，请用 task_status 核对）"
            return out
        if act == "say":
            kerr = _check_tool_arg_keys(data, ("text",))
            if kerr:
                return kerr
            text, err = _tool_str_arg(data, "text", required=True)
            if err:
                return err
            return _clean(await self.skills.say(text))
        if act == "go":
            kerr = _check_tool_arg_keys(data, ("x", "y", "z", "range_radius", "sneak"))
            if kerr:
                return kerr
            coords, err = _tool_xyz_arg(data)
            if err:
                return err
            radius, err = _tool_int_arg(data, "range_radius", required=False, default=1, minimum=1)
            if err:
                return err
            sneak, err = _tool_bool_arg(data, "sneak")
            if err:
                return err
            x, y, z = coords
            out = _clean(
                await self.skills.go(x, y, z, requester=requester, range_radius=radius, sneak=sneak)
            )
            ok, _neutral, _detail = _autonomy_result_state(out)
            if ok:
                self._focus_acted_turn = True
            return out
        if act == "turn":
            kerr = _check_tool_arg_keys(data, ("x", "y", "z"))
            if kerr:
                return kerr
            coords, err = _tool_xyz_arg(data)
            if err:
                return err
            x, y, z = coords
            return _clean(await self.skills.turn(x, y, z))
        if act == "swim":
            kerr = _check_tool_arg_keys(data, ("x", "y", "z", "timeout_ms"))
            if kerr:
                return kerr
            coords, err = _tool_xyz_arg(data)
            if err:
                return err
            timeout_ms, err = _tool_int_arg(data, "timeout_ms", required=False, default=0, minimum=0)
            if err:
                return err
            x, y, z = coords
            return _clean(await self.skills.swim(x, y, z, timeout_ms=timeout_ms or None))
        if act == "shield":
            kerr = _check_tool_arg_keys(data, ("hold_ms",))
            if kerr:
                return kerr
            hold_ms, err = _tool_int_arg(data, "hold_ms", required=False, default=1200)
            if err:
                return err
            return _clean(await self.skills.shield(hold_ms))
        if act == "commission":
            kerr = _check_tool_arg_keys(data, ("place",))
            if kerr:
                return kerr
            place, err = _tool_str_arg(data, "place", required=True)
            if err:
                return err
            result = await self.skills.commission_to_place(place, requester=requester)
            if result.get("notify_qq") and not result.get("duplicate"):
                umo = getattr(event, "unified_msg_origin", "") or ""
                if umo:
                    await self._notify_origin(umo, str(result.get("qq_text") or ""))
            if result.get("ok"):
                self._focus_acted_turn = True
            if self.audit is not None:
                self.audit.write(
                    {
                        "kind": "character.commission.tool",
                        "place": str(place),
                        "notify_qq": bool(result.get("notify_qq")),
                    }
                )
            return _clean(str(result.get("message") or ""))
        if act == "equip":
            kerr = _check_tool_arg_keys(data, ("item", "destination"))
            if kerr:
                return kerr
            item, err = _tool_str_arg(data, "item", required=True)
            if err:
                return err
            destination, err = _tool_str_arg(data, "destination", required=False, default="hand")
            if err:
                return err
            return _clean(await self.skills.equip(item, destination or "hand"))
        if act == "toss":
            kerr = _check_tool_arg_keys(data, ("item", "count"))
            if kerr:
                return kerr
            item, err = _tool_str_arg(data, "item", required=True)
            if err:
                return err
            count, err = _tool_int_arg(data, "count", required=False, default=1, minimum=1)
            if err:
                return err
            return _clean(await self.skills.toss(item, count))
        if act == "eat":
            kerr = _check_tool_arg_keys(data, ("item",))
            if kerr:
                return kerr
            item, err = _tool_str_arg(data, "item", required=False, default="")
            if err:
                return err
            return _clean(await self.skills.eat(item or None))
        if act == "interact":
            kerr = _check_tool_arg_keys(data, ("x", "y", "z"))
            if kerr:
                return kerr
            coords, err = _tool_xyz_arg(data)
            if err:
                return err
            x, y, z = coords
            return _clean(await self.skills.interact(x, y, z))
        if act == "follow":
            kerr = _check_tool_arg_keys(data, ("player",))
            if kerr:
                return kerr
            player, err = _tool_str_arg(data, "player", required=True)
            if err:
                return err
            return _clean(await self.skills.follow(player, requester=requester))
        if act == "offline":
            kerr = _check_tool_arg_keys(data, ("reason",))
            if kerr:
                return kerr
            reason, err = _tool_str_arg(data, "reason", required=False, default="")
            if err:
                return err
            return _clean(await self.skills.go_offline(reason, requester=requester))
        if act == "online":
            kerr = _check_tool_arg_keys(data, ())
            if kerr:
                return kerr
            result = await self.skills.come_online(requester=requester)
            if isinstance(result, dict):
                return _clean(str(result.get("message") or "已请求上线"))
            return _clean(str(result or "已请求上线"))
        return f"拒绝：未知 action {act}"

    async def _run_focus_action(self, act: str, data: dict[str, Any]) -> str:
        cfg = self.cfg
        if cfg is None or not getattr(getattr(cfg, "autonomy", None), "focus_enabled", False):
            return "拒绝：专注模式未启用"
        mgr = getattr(self, "focus", None)
        if mgr is None:
            return "拒绝：长期目标记录不可用"
        if act == "focus_status":
            kerr = _check_tool_arg_keys(data, ())
            if kerr:
                return kerr
            return _clean(mgr.describe())
        if act == "focus_set":
            kerr = _check_tool_arg_keys(data, ("goal", "max_turns", "max_minutes"))
            if kerr:
                return kerr
            goal, err = _tool_str_arg(data, "goal", required=True)
            if err:
                return err
            limits: dict[str, Any] = {}
            for key in ("max_turns", "max_minutes"):
                if key in data and data[key] is not None:
                    value, err = _tool_int_arg(data, key, required=True)
                    if err:
                        return err
                    limits[key] = value
            result = mgr.set_goal(goal, **limits)
            if not result.ok:
                return _clean(f"拒绝：{result.message}")
            return _clean(f"已设置长期目标：{result.focus['goal'] if result.focus else ''}")
        if act == "focus_pause":
            kerr = _check_tool_arg_keys(data, ("reason",))
            if kerr:
                return kerr
            reason, err = _tool_str_arg(data, "reason", required=False, default="")
            if err:
                return err
            result = mgr.pause(reason or "玩家暂停")
            if not result.ok:
                return _clean(f"没暂停成功：{result.message}")
            return "已暂停长期目标。"
        if act == "focus_resume":
            kerr = _check_tool_arg_keys(data, ())
            if kerr:
                return kerr
            result = mgr.resume()
            if not result.ok:
                return _clean(f"没恢复成功：{result.message}")
            return "已恢复长期目标，轮数、时长与连续失败次数重新计算。"
        kerr = _check_tool_arg_keys(data, ("reason",))
        if kerr:
            return kerr
        reason, err = _tool_str_arg(data, "reason", required=False, default="")
        if err:
            return err
        result = mgr.stop(reason or "已叫停")
        if not result.ok:
            return _clean(f"没叫停成功：{result.message}")
        return "已叫停长期目标。"

    async def _focus_tell_send(self, event: AstrMessageEvent, text: str) -> bool:
        umo = ""
        try:
            umo = str(getattr(event, "unified_msg_origin", "") or "")
        except Exception:  # noqa: BLE001
            umo = ""
        if not umo:
            return False
        ctx = getattr(self, "context", None)
        sender = getattr(ctx, "send_message", None)
        if callable(sender):
            try:
                result = await sender(umo, MessageChain().message(text))
                return True if result is None else bool(result)
            except Exception:  # noqa: BLE001
                return False
        fallback = getattr(self, "_send_task_notification_qq", None)
        if callable(fallback):
            try:
                return bool(await fallback(umo, text))
            except Exception:  # noqa: BLE001
                return False
        return False

    @filter.llm_tool(name="mc_tell_user")
    async def mc_tell_user(self, event: AstrMessageEvent, text: str = "") -> str:
        """给当前会话的用户发一条消息。只在专注模式里由游戏事件触发的轮次使用：这一轮的文字回复不会发给用户，
        有重要进展、遇到危险或需要用户决定时用它说一句；不要每一步都发，不要刷屏。
        要退出专注模式时不用它，直接结束专注，把话写在回复里。

        Args:
            text(string): 要发给用户的话
        """
        cfg = getattr(self, "cfg", None)
        mgr = getattr(self, "focus", None)
        if cfg is None or mgr is None or not bool(
            getattr(getattr(cfg, "autonomy", None), "focus_enabled", False)
        ):
            return _focus_json(False, "focus_disabled", "专注模式未启用。")
        autonomy_turn = self._autonomy_turn_id(event) if hasattr(self, "_autonomy_turn_id") else ""
        kind = MCAgentPlugin._focus_turn_kind(self, event, autonomy_turn)
        if kind != "wake":
            return _focus_json(False, "not_focus_turn", "mc_tell_user 只在专注模式里由游戏事件触发的轮次使用。")
        body = str(text or "").strip()
        if not body:
            return _focus_json(False, "bad_argument", "消息不能是空的。")
        try:
            if event.get_extra("mcagent_tell_user_sent"):
                return _focus_json(False, "too_frequent", "这一轮已经给用户发过消息了，不要刷屏。")
        except Exception:  # noqa: BLE001
            pass
        try:
            umo = str(getattr(event, "unified_msg_origin", "") or "")
        except Exception:  # noqa: BLE001
            umo = ""
        key = umo or "default"
        now = time.monotonic()
        last = getattr(self, "_focus_tell_last", None)
        if not isinstance(last, dict):
            last = {}
            try:
                self._focus_tell_last = last
            except Exception:  # noqa: BLE001
                pass
        if last.get(key) is not None and now - float(last.get(key, 0)) < FOCUS_TELL_COOLDOWN_SECONDS:
            return _focus_json(False, "too_frequent", "刚刚已经给用户发过消息了，不要刷屏。")
        sent = await MCAgentPlugin._focus_tell_send(self, event, body[:2000])
        if not sent:
            self._autonomy_audit({"kind": "focus.tell_user", "ok": False})
            return _focus_json(False, "send_failed", "消息没发出去。")
        last[key] = now
        try:
            event.set_extra("mcagent_tell_user_sent", True)
        except Exception:  # noqa: BLE001
            pass
        self._autonomy_audit({"kind": "focus.tell_user", "ok": True, "text": sanitize_text(body, 120)})
        return _focus_json(True)

    @filter.llm_tool(name="mc_focus_end")
    async def mc_focus_end(self, event: AstrMessageEvent, reason: str = "") -> str:
        """退出专注模式。总目标完成了、做不下去了需要用户决定、或者用户要你停下时调用。
        退出后这一轮的文字回复就会直接发给用户，把情况写在回复里；已经下达的目标照常进行。

        Args:
            reason(string): 为什么停下，一句话
        """
        cfg = getattr(self, "cfg", None)
        mgr = getattr(self, "focus", None)
        if cfg is None or mgr is None or not bool(
            getattr(getattr(cfg, "autonomy", None), "focus_enabled", False)
        ):
            return _focus_json(False, "focus_disabled", "专注模式未启用。")
        result = mgr.stop(reason or "模型结束专注")
        if not result.ok:
            return _focus_json(True, was_focused=False)
        self._autonomy_audit({"kind": "focus.ended", "reason": sanitize_text(str(reason or ""), 120)})
        return _focus_json(
            True,
            was_focused=True,
            hint="专注模式结束了。这一轮的回复会直接发给用户：在回复里告诉用户结果和原因。",
        )

    @filter.llm_tool(name="mc_actions")
    async def mc_actions(self, event: AstrMessageEvent, category: str = "all") -> str:
        """查看当前可用的基本动作（L2，人类底层步骤）和已注册任务目录（含参数说明）；用 mc_do 做动作或提交任务前先看这里。

        Args:
            category(string): all（默认，动作+任务）/ actions（只列基本动作）/ tasks（只列已注册任务）
        """
        actor, err = self._authorize_tool(event)
        if actor is None:
            return err
        if self.skills is None:
            return "角色控制未启用"
        cat = str(category or "all").strip().lower()
        cat = _ACTION_CATEGORY_ALIASES.get(cat, cat)
        if cat not in ("all", "actions", "tasks"):
            return "拒绝：未知 category（可用：all / actions / tasks）"
        try:
            return _clean(await self.skills.actions_catalog(cat))
        except Exception as exc:  # noqa: BLE001
            return _clean(f"读取动作目录失败：{sanitize_text(str(exc), 120)}")

    @filter.llm_tool(name="mc_do")
    async def mc_do(self, event: AstrMessageEvent, action: str = "", params: Any = None) -> str:
        """让你自己在游戏里的 MC 角色做事：做一个基本动作，或做一件多步骤的事（整平、砍树、采集、合成、建造等；先用 mc_actions 查看可用的动作/事情与参数）。

        action 填基本动作名（go_to / dig_block / place_block / open / take / put / craft / equip / eat / close / observe）
        或已注册事情名（如 woodcut.gather / terrain.flatten / build.structure / craft.item）。params 是参数 JSON 对象，无参数可省略或 {}。
        返回的是角色此刻的状态和结果（做完了 / 停下了缺什么 / 正在做及进度）；对玩家请用第一人称自然地说，不要提任务号、任务名、参数名或错误码。
        go_to 可用 x/y/z 坐标或 place（已登记地点名）；写方块、打开容器、用工作台必须落在授权范围内，越界会被拒绝；
        容器操作必须先 open 拿到返回里的 window_id，再把同一个 window_id 传给 take/put/close（不传或编号不符会失败）；
        place_block 必须显式给 item；craft 合成 3×3 配方需显式给 station 或 station_radius（2×2 手搓不需要）；eat 不传 item 时自动选背包食物；
        terrain.flatten 还可用 option（auto/gravel/sponge/hand，缺省 auto）指定排水填坑方案，dry_run=true 只勘察并返回备货报价（不动方块）；
        缺料或方案不适用时会停下，用 mc_task(action=status) 能看到备货报价和缺口：把报价告诉用户让其备料，或用 option 换方案后重新提交。
        只填区域、地点、物品、数量、尺寸等语义参数：region 可填 mc_actions 任务目录里列出的已登记区域名，也可直接填坐标
        {min:[x,y,z], max:[x,y,z]}、{center:[x,y,z], radius} 或 "x1,y1,z1,x2,y2,z2"；place/anchor 可填已登记地点名或坐标 {x,y,z,range}；
        坐标是否允许受配置的区域白名单/黑名单约束，越界会被拒绝。用户用自然语言说范围时，按上下文里的调用方/角色位置和用户所指自行选区域或坐标，
        不要让用户点任务名或区域 ID；例如 terrain.flatten 填 region 与可选 height/fill，
        build.structure 填 region、shape、width/height/length 与可选 material/anchor；build.design 填 region、kind:template|village|plan（按 kind 给 template/village/plan 名称，可选 scale/orientation/anchor）；craft.item 填 item 与可选 count/region，
        禁止逐块坐标清单。一次只能做一个改变世界的动作；
        超时或结果未知时不要重发，先用 mc_observe 或 mc_task(action=status) 核对；做不到时如实说明原因。

        Args:
            action(string): 基本动作名或已注册事情名
            params(object): 参数 JSON 对象（键值对），无参数可省略或 {}
        """
        actor, err = self._authorize_tool(event)
        if actor is None:
            return err
        if self.skills is None:
            return "角色控制未启用"
        name, err = _tool_str_arg({"action": action}, "action", required=True)
        if err:
            return err
        data, parse_err = _parse_tool_args(params, label="params")
        if parse_err:
            return parse_err
        requester = str(actor.user_id or event.get_sender_id() or "")
        origin_kind, origin_ref = self._task_origin(event)
        try:
            return _clean(
                await self.skills.run_do(
                    name, data, requester=requester, origin_kind=origin_kind, origin_ref=origin_ref
                )
            )
        except Exception as exc:  # noqa: BLE001
            return _clean(f"动作执行失败：{sanitize_text(str(exc), 120)}")

    @filter.llm_tool(name="mc_observe")
    async def mc_observe(self, event: AstrMessageEvent, radius: float = 6.0, block: str = "") -> str:
        """观察你自己的 MC 角色：状态、背包、脚边与周围可见方块、附近地标和可见实体（只读；不移动、不挖、不放）。

        Args:
            radius(number): 观察半径（0–32 格，默认 6），决定可见方块与实体的范围
            block(string): 可选，只看某一种方块（方块名，如 oak_log）；留空看全部
        """
        actor, err = self._authorize_tool(event)
        if actor is None:
            return err
        if self.skills is None:
            return "角色控制未启用"
        value, err = _tool_number_arg({"radius": radius}, "radius", required=False, default=6.0)
        if err:
            return err
        if value is None or value <= 0 or value > 32:
            return "拒绝：radius 必须在 0–32 之间"
        block_name, err = _tool_str_arg({"block": block}, "block", required=False, default="")
        if err:
            return err
        block_name = (block_name or "").strip().lower()
        if block_name and not re.fullmatch(r"[a-z0-9_]{1,64}", block_name):
            return "拒绝：block 必须是方块名（如 oak_log）"
        try:
            return _clean(await self.skills.observe(value, block=block_name or None))
        except Exception as exc:  # noqa: BLE001
            return _clean(f"观察失败：{sanitize_text(str(exc), 120)}")

    @filter.llm_tool(name="mc_task")
    async def mc_task(
        self,
        event: AstrMessageEvent,
        action: str = "status",
        task_id: str = "",
        text: str = "",
        plan: Any = None,
        template: str = "",
        params: Any = None,
        replan: bool = True,
    ) -> str:
        """查看、叫停、追加要求、改计划、启动组合模板或恢复暂停目标（由 mc_do 发起；也可查看基本动作的运行状态）。

        status 会显示状态、原因、结果摘要，以及当前目标、计划进度、补做记录与卡点；缺料、缺工具或停下时会带备货报价；返回里不含任务号。
        cancel 叫停当前正在做的事（不填 task_id 时优先叫停用户交代的事），关联目标一并停下。
        append 给当前目标追加一条要求（text 必填，不打断正在执行的步骤；replan 默认 true，
        当前步骤还没开始时会按新要求重新展开并提交计划；已暂停的目标不会自动恢复）。
        plan 修改当前目标的计划步骤（plan 传步骤 JSON 数组，每步 {"task":"已注册任务名","params":{...}}，
        只允许任务目录里的任务和语义参数；不合法会被拒绝并说明原因；当前步骤执行中需先叫停）。
        template 启动管理员预定义组合模板（template 填模板名，params 传模板参数对象，如 {"region":"yard"}）；
        模板名、参数或任务未注册会被拒绝且不创建目标；启动后自动提交第一步并逐步推进。
        resume 恢复因自动补做耗尽而暂停的目标，继续原步骤（不填 task_id 时恢复当前暂停目标）。

        Args:
            action(string): status（默认）/ cancel（叫停）/ append（追加要求）/ plan（改计划）/ template（启动组合模板）/ resume（恢复暂停目标）
            task_id(string): 可选内部编号；一般留空即可
            text(string): action=append 时的追加要求内容
            plan(object): action=plan 时的步骤 JSON 数组，如 [{"task":"woodcut.gather","params":{"count":2}}]
            template(string): action=template 时的模板名（先用 mc_actions(category=tasks) 查看可用模板）
            params(object): action=template 时的模板参数对象，如 {"region":"yard"}
            replan(boolean): action=append 时是否重新展开等待中的计划，默认 true
        """
        actor, err = self._authorize_tool(event)
        if actor is None:
            return err
        if self.skills is None:
            return "角色控制未启用"
        act = str(action or "status").strip().lower()
        act = _TASK_ACTION_ALIASES.get(act, act)
        if act not in ("status", "cancel", "append", "plan", "template", "resume"):
            return "拒绝：未知 action（可用：status / cancel / append / plan / template / resume）"
        tid, err = _tool_str_arg({"task_id": task_id}, "task_id", required=False, default="")
        if err:
            return err
        try:
            if act == "status":
                return _clean(await self.skills.task_status(tid or None))
            if act == "append":
                note, err = _tool_str_arg({"text": text}, "text", required=True)
                if err:
                    return err
                replan_flag, err = _tool_bool_arg({"replan": replan}, "replan", default=True)
                if err:
                    return err
                return _clean(await self.skills.task_append(note, tid or None, replan=replan_flag))
            if act == "plan":
                steps = plan
                if steps is None:
                    return "拒绝：缺少 plan（步骤 JSON 数组）"
                if isinstance(steps, str):
                    raw = steps.strip()
                    if not raw:
                        return "拒绝：缺少 plan（步骤 JSON 数组）"
                    try:
                        steps = json.loads(raw)
                    except (TypeError, ValueError):
                        return "拒绝：plan 不是合法 JSON 数组"
                if not isinstance(steps, list):
                    return "拒绝：plan 必须是步骤 JSON 数组"
                return _clean(await self.skills.task_plan(steps, tid or None))
            if act == "template":
                name, err = _tool_str_arg({"template": template}, "template", required=True)
                if err:
                    return err
                data, parse_err = _parse_tool_args(params, label="params")
                if parse_err:
                    return parse_err
                requester = str(actor.user_id or event.get_sender_id() or "")
                origin_kind, origin_ref = self._task_origin(event)
                return _clean(
                    await self.skills.task_template(
                        name, data, requester=requester, origin_kind=origin_kind, origin_ref=origin_ref
                    )
                )
            if act == "resume":
                return _clean(await self.skills.task_resume(tid or None))
            out = _clean(self.skills.stop(tid or None))
            pending = getattr(self, "_last_stop_task", None)
            self._last_stop_task = None
            if pending is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(pending), timeout=5.0)
                except Exception:  # noqa: BLE001
                    out += "（取消信号可能仍在发送，请用 mc_task(action=status) 核对）"
            return out
        except Exception as exc:  # noqa: BLE001
            return _clean(f"任务操作失败：{sanitize_text(str(exc), 120)}")

    @filter.llm_tool(name="mc_place")
    async def mc_place(
        self,
        event: AstrMessageEvent,
        action: str = "list",
        name: str = "",
        x: Any = None,
        y: Any = None,
        z: Any = None,
        player: str = "",
        range: Any = None,
        stay_seconds: Any = None,
    ) -> str:
        """查看或管理已登记地点（地点名可直接作为 go/commission/任务参数里的 place 使用）。

        action 与参数：
        list：查看全部已登记地点与坐标、维度、半径、来源（无需其他参数）。
        add：新增地点；name 必填。x/y/z 可省略，省略时用 mono 当前在线角色的位置（也可填 player 指定在线玩家名取其实时位置，普通成员仅限自己的绑定玩家）。
        update：修改已有地点（必须已存在，未给出的字段保留原值）；普通成员只能修改/删除 LLM 自行登记的地点，服主与管理员登记的地点只有管理员能改。
        remove：删除已有地点（权限同 update）。
        range：到达判定半径 1–64（省略按默认 2 或保留原值）；stay_seconds：到达后停留秒数 0–3600（省略按默认 10 或保留原值）。
        服主也可在游戏内用 /mc place set <名字> [x y z] 登记、/mc place del <名字> 删除、/mc place list 查看。

        Args:
            action(string): 动作：list / add / update / remove
            name(string): 地点名（1–32 字符：中文/字母/数字/_.-）；list 可省略
            x(number): 可选，坐标 X（与 y、z 一起填写；三个都省略表示取当前位置）
            y(number): 可选，坐标 Y
            z(number): 可选，坐标 Z
            player(string): 可选，取该在线玩家当前位置作为地点坐标（省略坐标时用；留空表示 mono 当前在线角色）
            range(number): 可选，到达判定半径 1–64
            stay_seconds(number): 可选，到达后停留秒数 0–3600
        """
        actor, err = self._authorize_tool(event)
        if actor is None:
            return err
        if self.skills is None:
            return "角色控制未启用"
        act = str(action or "list").strip().lower()
        act = _PLACE_ACTION_ALIASES.get(act, act)
        if act == "list":
            return _clean(await self.skills.places_text())
        if act not in ("add", "update", "remove"):
            return _clean(f"拒绝：未知 action {action!r}（可用：list / add / update / remove）")
        place_name, err = _tool_str_arg({"name": name}, "name", required=True)
        if err:
            return err
        assert place_name is not None
        privileged = actor.role == "admin"
        requester = str(actor.user_id or event.get_sender_id() or "")
        actor_name = str(actor.name or requester)
        if act == "remove":
            return _clean(
                await self.skills.place_remove(
                    name=place_name, actor=actor_name, privileged=privileged, source="llm"
                )
            )
        data = {"x": x, "y": y, "z": z, "range": range, "stay_seconds": stay_seconds}
        given = [key for key in ("x", "y", "z") if data.get(key) is not None]
        if given and len(given) != 3:
            return "拒绝：坐标必须同时提供 x、y、z（或全部省略，取玩家/角色当前位置）"
        coords: tuple[float, float, float] | None = None
        if given:
            coords, err = _tool_xyz_arg(data)
            if err:
                return err
        rng_value: int | None = None
        if range is not None:
            rng_value, err = _tool_int_arg(data, "range", required=False, minimum=1)
            if err:
                return err
            if rng_value is not None and rng_value > 64:
                return "拒绝：range 需在 1–64 之间"
        stay_value: float | None = None
        if stay_seconds is not None:
            stay_value, err = _tool_number_arg(data, "stay_seconds", required=False, default=10.0)
            if err:
                return err
            if stay_value is not None and (stay_value < 0 or stay_value > 3600):
                return "拒绝：stay_seconds 需在 0–3600 之间"
        target_player = str(player or "").strip()
        if coords is None and target_player and not privileged:
            allowed = {str(n).lower() for n in (actor.mc_names or []) if n}
            if target_player.lower() not in allowed:
                return "拒绝：普通成员只能用自己的绑定玩家或 mono 当前在线角色的位置；请省略 player 或直接给出坐标"
        return _clean(
            await self.skills.place_set(
                action=act,
                name=place_name,
                x=coords[0] if coords else None,
                y=coords[1] if coords else None,
                z=coords[2] if coords else None,
                player=target_player,
                range_value=rng_value,
                stay_seconds=stay_value,
                actor=actor_name,
                privileged=privileged,
                source="llm",
            )
        )

    @filter.llm_tool(name="mc_command_exec")
    async def mc_command_exec(self, event: AstrMessageEvent, command: str = "") -> str:
        """在 Minecraft 服务器执行受控服务器指令（仅管理员；只读/白名单/需审批，未列出一律拒绝）。

        Args:
            command(string): 要执行的服务器指令（不带前导斜杠），例如 weather clear 或 give @s bread 16
        """
        actor, err = self._authorize_tool(event, admin_only=True)
        if actor is None:
            return err
        assert self.approval_flow is not None and self.cfg is not None and self.link is not None
        raw = (command or "").strip()
        if raw.startswith("/"):
            raw = raw[1:].strip()
        if not raw:
            return "拒绝：命令为空"
        server_id = self.link.session.node_id if self.link.session is not None else ""
        outcome = await self.approval_flow.request(
            actor,
            raw,
            server_id=server_id,
            origin_umo=event.unified_msg_origin,
            origin="llm_tool",
        )
        if outcome.action == "execute":
            return await self._run_command(outcome.canonical, actor)
        if outcome.action == "deny":
            if outcome.delivery_failed:
                return outcome.reason
            return f"拒绝：{outcome.reason}"
        if outcome.action == "need_approval":
            pending = outcome.pending
            if pending is None:
                return f"需要审批，但未能创建审批请求：{outcome.reason}"
            same_chat = bool(
                event.is_private_chat()
                and pending.admin_identity
                and str(event.get_platform_id() or "") == pending.admin_identity[0]
                and actor.name == pending.admin_name
            )
            ttl = self.cfg.approval.ttl_seconds
            if same_chat:
                return (
                    f"需要服主审批（请求 {pending.request_id}）：验证码已作为【MC Agent 审批】系统消息"
                    f"发到当前这个私聊对话里（就在你和 {pending.admin_name} 之间），{ttl} 秒内有效。"
                    "对方就是审批人本人，请直接让对方回复本对话里的 8 位验证码即可；"
                    "不要说“已发到管理员QQ私聊”“去查私聊/找管理员”，也不要索要、猜测或展示验证码。"
                )
            return (
                f"需要管理员审批（请求 {pending.request_id}）：验证码已私聊发给服主 {pending.admin_name}"
                f"（不在当前会话中），{ttl} 秒内有效。请告知对方命令已提交、需要等服主确认；"
                "不要向任何人索要、猜测或展示验证码。"
            )
        return f"拒绝：未知决策 {outcome.action}"
