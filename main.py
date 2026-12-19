"""AstrBot plugin entry for MC Agent.

Responsibilities:
  * run the WebSocket link server that the Fabric mod connects to;
  * hard-intercept messages from ``adapters.ops`` before they can reach the LLM
    (high-priority custom filter + ``stop_event``), routing them only to
    deterministic handlers: approval-code replies, QQ<->MC bridge, admin commands;
  * expose LLM tools (``mc_status`` / ``mc_players_list`` / ``mc_player_get`` /
    ``mc_command_exec``) that are only usable on ``adapters.llm``;
  * run the policy pipeline: identity -> whitelist rules -> small AI -> approval.

Messages from adapters that are in neither list are ignored (fail-closed).
"""

import asyncio
import logging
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

from .mcagent.approval import ApprovalManager
from .mcagent.audit import AuditLog
from .mcagent.character import CharacterService
from .mcagent.bridge import Bridge, sanitize_text
from .mcagent.channels import DualApprovalChannel, MCPrivateApprovalChannel, QQPrivateApprovalChannel
from .mcagent.config import Config, ConfigError, load_config
from .mcagent.context import build_llm_context
from .mcagent.identity import Actor, IdentityService
from .mcagent.ingress import (
    TrafficRouter,
    handle_qq_bind,
    is_admin_command,
    ops_group_route,
    ops_private_route,
)
from .mcagent.player_client import MccBridgeClient
from .mcagent.privacy import Audience, ConsentStore
from .mcagent.queries import format_player_for_llm, format_players_for_llm, format_status_for_llm
from .mcagent.state import StateStore
from .mcagent.tasks import TaskManager
from .mcagent.link.outbound import OutboundLink
from .mcagent.link.server import (
    LinkNotConnected,
    LinkRemoteError,
    LinkServer,
    LinkTimeout,
)
from .mcagent.pipeline import PolicyEngine
from .mcagent.rules import CommandPolicy
from .mcagent.small_ai import CallableSmallAI, UnavailableSmallAI

PLUGIN_NAME = "astrbot_plugin_mcagent"
MC_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,16}$")
TOOL_OUTPUT_LIMIT = 2000
_OP_GROUP_SEND_TIMEOUT = 10.0

# The custom filter runs in the waking stage, before the plugin instance is
# guaranteed to be reachable from the filter, so the active ops adapter ids live
# in a module-level set updated on every plugin __init__.
_OPS_ADAPTER_IDS: set[str] = set()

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


def _clean(text: Any, limit: int = TOOL_OUTPUT_LIMIT) -> str:
    if not isinstance(text, str):
        text = "" if text is None else str(text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(ch for ch in text if ch == "\n" or ch == "\t" or ord(ch) >= 32)
    text = text.replace("\x7f", "")
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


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
        self.policy_engine: PolicyEngine | None = None
        self.audit: AuditLog | None = None
        self.bridge: Bridge | None = None
        self.state: StateStore | None = None
        self.privacy: ConsentStore | None = None
        self.character: CharacterService | None = None
        self._mc_connected = False
        self._tasks: set[asyncio.Task] = set()
        self._origin_sessions: dict[str, str] = {}
        self._started = False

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
        self.identity = IdentityService(cfg, data_dir)
        if cfg.features.privacy or cfg.features.approval or cfg.features.embodiment:
            try:
                self.state = StateStore(data_dir / "mono-a.sqlite3")
            except Exception as exc:  # noqa: BLE001
                logger.error(f"[mcagent] 本地状态库初始化失败：{exc}")
                self.state = None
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
        if cfg.features.privacy and self.state is not None:
            try:
                self.privacy = ConsentStore(self.state, self.identity)
            except Exception as exc:  # noqa: BLE001
                logger.error(f"[mcagent] 隐私授权存储初始化失败（能力关闭）：{exc}")
                self.privacy = None

        # 角色控制（L1 / MCC 桥接）：只连本机回环地址，配置校验已在 load_config 完成。
        if cfg.features.embodiment and self.state is not None:
            try:
                pc = cfg.player_client
                client = MccBridgeClient(pc.base_url, timeout_seconds=pc.timeout_seconds)
                self.character = CharacterService(
                    client,
                    TaskManager(self.state, clock=time.time),
                    audit=self.audit,
                    max_message_length=cfg.limits.chat_max_length,
                    max_move_distance=pc.max_move_distance,
                    nav_timeout_seconds=pc.nav_timeout_seconds,
                    follow_interval_seconds=pc.follow_interval_seconds,
                    follow_distance=pc.follow_distance,
                    follow_timeout_seconds=pc.follow_timeout_seconds,
                    lookup_player=self._lookup_player,
                    notify=self._notify_origin,
                )
                logger.info(f"[mcagent] 角色控制已启用：MCC 桥接 {pc.base_url}")
            except Exception as exc:  # noqa: BLE001
                logger.error(f"[mcagent] 角色控制初始化失败（能力关闭）：{exc}")
                self.character = None
        elif cfg.features.embodiment:
            logger.warning("[mcagent] features.embodiment=true 但本地状态库不可用，角色控制已关闭")

        _OPS_ADAPTER_IDS.clear()
        _OPS_ADAPTER_IDS.update(cfg.adapters.ops)

        if cfg.adapters.ops and not cfg.bridge.ops_group_id:
            logger.warning("[mcagent] bridge.ops_group_id 为空：ops 适配器上的任意群消息都会被当作桥接群")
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

    async def terminate(self) -> None:
        if self.character is not None:
            self.character.cancel_runners()
        for task in list(self._tasks):
            task.cancel()
        self._tasks.clear()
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
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("[mcagent] 维护任务出错")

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

    async def _lookup_player(self, player: str) -> dict[str, Any] | None:
        """通过服务器模组链路查询在线玩家坐标（只用于角色任务定位目标，不输出到聊天）。"""

        if self.link is None or self.cfg is None or not self.link.is_connected():
            return None
        try:
            result = await self.link.request(
                "player.get", {"player": player}, timeout=float(self.cfg.link.request_timeout_seconds)
            )
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(result, dict) or not isinstance(result.get("position"), dict):
            return None
        return result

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
        if event == "chat" and self.bridge is not None:
            await self.bridge.on_mc_chat(data)
            return
        if self.identity is not None:
            if event == "player.join":
                self.identity.on_player_join(str(data.get("player_name", "")))
            elif event == "player.leave":
                self.identity.on_player_leave(str(data.get("player_name", "")))
            elif event == "identity.bind":
                outcome = self.identity.self_bind_from_mc(
                    str(data.get("qq", "")), str(data.get("mc_name", ""))
                )
                if self.audit is not None:
                    self.audit.write({
                        "kind": "identity.bind.mc",
                        "mc_name": outcome.mc_name or str(data.get("mc_name", ""))[:16],
                        "result": outcome.kind,
                    })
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
        if event == "admin.request":
            await self._handle_admin_request(data)
        elif event == "approval.reply":
            await self._handle_approval_reply(data)
        if self.audit is not None:
            self.audit.write({"kind": "mc.event", "event": event, "data": data})

    async def _handle_admin_request(self, data: dict) -> None:
        """M01/M02：模组侧 PlayerCommandGate 拦截的真人直输敏感命令，接入审批流。

        原命令已在模组侧取消（不重放）；这里按现有策略引擎建立申请并投递到审批通道。
        管理员名字（actor）必须能解析出 ops 身份，否则策略引擎会 fail-closed 拒绝。
        """
        if self.cfg is None or self.policy_engine is None or self.approval is None or self.approval_channel is None:
            return
        actor_name = str(data.get("actor", "")).strip()
        command = str(data.get("command", "")).strip()
        request_id = str(data.get("request_id", "")).strip()
        if not actor_name or not command:
            return
        server_id = self.link.session.node_id if self.link is not None and self.link.session is not None else ""
        actor = Actor(adapter_id="mc", user_id=actor_name, role="admin", name=actor_name, mc_name=actor_name)
        try:
            decision = await self.policy_engine.evaluate(actor, command, server_id)
        except Exception as exc:  # noqa: BLE001
            if self.audit is not None:
                self.audit.write({"kind": "admin.request.error", "request_id": request_id, "error": sanitize_text(str(exc), 160)})
            return
        if decision.action == "need_approval" and decision.pending is not None:
            pending = decision.pending
            delivered = await self.approval_channel.deliver(pending, decision.code)
            if not delivered:
                self.approval.cancel(pending)
                if self.audit is not None:
                    self.audit.write({"kind": "approval.delivery_failed", "request_id": pending.request_id, "origin": "mc_direct", "mod_request_id": request_id})
                return
            if self.audit is not None:
                self.audit.write({"kind": "approval.prompted", "request_id": pending.request_id, "origin": "mc_direct", "mod_request_id": request_id, "admin": pending.admin_name, "requester": pending.requester, "tier": pending.tier})
        elif decision.action != "execute":
            if self.audit is not None:
                self.audit.write({"kind": "admin.request.denied", "request_id": request_id, "actor": actor_name, "reason": decision.reason})
        # execute 分支不重放原输入：模组侧已取消，放行类命令走原生命令路径

    async def _handle_approval_reply(self, data: dict) -> None:
        """M03：服主在 MC 内 /mc approve|reject 的私有事件，进入同一审批记录。"""
        if self.approval is None or self.cfg is None:
            return
        request_id = str(data.get("request_id", "")).strip()
        decision = str(data.get("decision", "")).strip()
        actor_name = str(data.get("actor", "")).strip()
        if not request_id:
            return
        result = self.approval.decide_mc(request_id, decision, actor_name)
        if self.audit is not None:
            self.audit.write({"kind": "approval.reply.mc", "request_id": request_id, "actor": actor_name, "result": result.kind})
        if result.kind == "approved" and result.pending is not None:
            await self._execute_approved(result.pending)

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

    def _resolve_actor(self, event: AstrMessageEvent) -> Actor:
        assert self.identity is not None
        return self.identity.resolve_any(
            event.get_platform_id(),
            self._candidate_user_ids(event),
            event.get_sender_name() or "",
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

    async def _execute_approved(self, pending) -> str:
        assert self.audit is not None
        self.audit.write(
            {
                "kind": "approval.consumed",
                "request_id": pending.request_id,
                "admin": pending.admin_name,
                "command": pending.command,
            }
        )
        actor = Actor(
            adapter_id=pending.admin_identity[0],
            user_id=pending.admin_identity[1],
            role="admin",
            name=pending.admin_name,
            mc_name="",
        )
        if self.approval is not None:
            if not self.approval.claim_execution(pending.request_id):
                return f"请求 {pending.request_id}：已处理或不可再次执行"
        proof = {
            "channel": pending.channel,
            "request_id": pending.request_id,
            "admin": pending.admin_name,
            "command_hash": pending.command_hash,
            "approved_at": int(time.time()),
        }
        execution_key = self.approval.execution_key(pending.request_id) if self.approval is not None else ""
        text = await self._run_command(pending.command, actor, proof=proof, idempotency_key=execution_key)
        status = "unknown" if text.startswith("结果未知") else ("done" if text.startswith("已执行") else "failed")
        if self.approval is not None:
            self.approval.finish_execution(pending.request_id, status, text[:180])
        umo = self._origin_sessions.pop(pending.request_id, "")
        if umo:
            await self._notify_origin(umo, f"[MC Agent] 审批请求 {pending.request_id} 已确认：{text}")
        return f"请求 {pending.request_id}：{text}"

    # ------------------------------------------------------------------ admin commands
    @staticmethod
    def _is_admin_command(text: str) -> bool:
        return is_admin_command(text)

    async def _handle_admin_command(self, actor: Actor, text: str, adapter_id: str) -> str:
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
        if sub == "pending":
            pending = self.identity.pending_list()
            if not pending:
                return "没有待映射的 QQ 用户"
            lines = [
                f"- {item.get('adapter_id')}:{item.get('user_id')} 昵称={item.get('nickname', '')} "
                f"次数={item.get('count', 0)} 最近：{_clean(str(item.get('last_text', '')), 40)}"
                for item in pending[:30]
            ]
            return "待映射用户（用 /mcagent map <adapter_id> <user_id> <MC名> 绑定）：\n" + "\n".join(lines)
        if sub == "map":
            if len(args) < 4:
                return "用法：/mcagent map <adapter_id> <user_id> <MC名>"
            target_adapter, target_user, mc_name = args[1], args[2], args[3]
            if not MC_NAME_RE.match(mc_name):
                return "MC 名只能是 1–16 位字母、数字或下划线"
            try:
                self.identity.map_user(target_adapter, target_user, mc_name)
            except ValueError as exc:
                return f"绑定失败：{exc}"
            if self.audit is not None:
                self.audit.write(
                    {
                        "kind": "mapping.added",
                        "by": actor.to_dict(),
                        "target": {"adapter_id": target_adapter, "user_id": target_user, "mc_name": mc_name},
                    }
                )
            return f"已绑定 {target_adapter}:{target_user} → {mc_name}"
        return (
            "MC Agent 指令：\n"
            "/mcagent status — 连接与分流状态\n"
            "/mcagent players — 在线玩家\n"
            "/mcagent pending — 待映射 QQ 用户\n"
            "/mcagent map <adapter_id> <user_id> <MC名> — 绑定映射"
        )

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
            actor = self.identity.resolve_any(adapter_id, candidates, nickname)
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
                    assert self.approval is not None
                    # pending.admin_identity is the admin's configured ops identity; use it
                    # for verification even if unified_id rewrote the event's sender id.
                    verify_uid = canonical_user_id
                    ops_identity = self.identity.ops_identity(actor.name)
                    if ops_identity is not None and ops_identity[0] == adapter_id:
                        verify_uid = ops_identity[1]
                    result = self.approval.verify_reply(adapter_id, verify_uid, text, actor.name)
                    if result.kind != "no_pending":
                        consumed = True
                        if self.audit is not None:
                            self.audit.write(
                                {
                                    "kind": "approval.reply",
                                    "actor": actor.to_dict(),
                                    "result": result.kind,
                                    "request_id": result.pending.request_id if result.pending else "",
                                }
                            )
                        if result.kind == "consumed" and result.pending is not None:
                            replies.append(await self._execute_approved(result.pending))
                        else:
                            replies.append(result.message)
                # route == "pass": not ops traffic — leave the event alone so the normal
                # LLM chat pipeline still answers on this adapter.
                return

            group_id = str(event.get_group_id() or "")
            if self.cfg.bridge.ops_group_id and group_id != self.cfg.bridge.ops_group_id:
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
                reply = handle_qq_bind(self.identity, adapter_id, canonical_user_id, text, self.privacy)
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
        """在请求 LLM 前追加当前会话事实：私聊/群聊、对方是谁、审批验证码是否就在本会话、MC 角色归属。"""
        try:
            if self.cfg is None or self.router is None or self.identity is None:
                return
            adapter_id = event.get_platform_id()
            if not self.router.is_llm(adapter_id):
                return
            actor = self._resolve_actor(event)
            sender_name = str(event.get_sender_name() or "")
            actor_name = actor.name if actor.role == "admin" and actor.name else (actor.name or sender_name)
            note = build_llm_context(
                is_private=bool(event.is_private_chat()),
                group_id=str(event.get_group_id() or ""),
                adapter_id=str(adapter_id or ""),
                sender_name=sender_name,
                actor_name=actor_name,
                actor_role=actor.role,
                owner_name=self.cfg.owner_name,
                approval_enabled=bool(self.cfg.features.approval),
                embodiment_enabled=bool(self.cfg.features.embodiment and self.character is not None),
            )
            req.system_prompt = (req.system_prompt or "") + "\n\n" + note
        except Exception:  # noqa: BLE001
            logger.exception("[mcagent] 注入会话上下文失败")

    # ------------------------------------------------------------------ LLM tools
    @filter.llm_tool(name="mc_status")
    async def mc_status(self, event: AstrMessageEvent) -> str:
        """查询 Minecraft 服务器当前状态：是否连接、节点、版本、在线人数、运行时长，以及你自己在游戏中的角色名。"""
        actor, err = self._authorize_tool(event)
        if actor is None:
            return err
        assert self.link is not None and self.cfg is not None
        if not self.link.is_connected():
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

    @filter.llm_tool(name="mc_players_list")
    async def mc_players_list(self, event: AstrMessageEvent) -> str:
        """列出 Minecraft 服务器当前在线玩家，并标明哪个是你自己在游戏中的角色（is_bot=true 的是你自己，不是假人）。"""
        actor, err = self._authorize_tool(event)
        if actor is None:
            return err
        assert self.link is not None and self.cfg is not None
        if not self.link.is_connected():
            return "服务器未连接"
        try:
            result = await self.link.request("players.list", {}, timeout=float(self.cfg.link.request_timeout_seconds))
        except LinkTimeout:
            return "查询超时，玩家列表未知"
        except LinkRemoteError as exc:
            return f"查询失败：{_clean(exc.message, 200)}"
        except Exception as exc:  # noqa: BLE001
            return f"查询失败：{sanitize_text(str(exc), 120)}"
        return _clean(format_players_for_llm(result))

    @filter.llm_tool(name="mc_player_get")
    async def mc_player_get(self, event: AstrMessageEvent, player: str = "") -> str:
        """查询单个 Minecraft 玩家的血量、饥饿、模式、维度、坐标与背包摘要。

        若返回的玩家 is_bot=true，它就是你自己在游戏中的角色（mono 的化身），不是假人。

        Args:
            player(string): 玩家名（MC 名）。普通成员只能查询自己绑定的玩家名。
        """
        actor, err = self._authorize_tool(event)
        if actor is None:
            return err
        target = (player or "").strip()
        if not target:
            return "请提供玩家名"
        if actor.role != "admin" and target.lower() != actor.mc_name.lower():
            return "拒绝：普通成员只能查询自己的玩家信息"
        assert self.link is not None and self.cfg is not None
        if not self.link.is_connected():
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

    @filter.llm_tool(name="mc_command_exec")
    async def mc_command_exec(self, event: AstrMessageEvent, command: str = "") -> str:
        """在 Minecraft 服务器执行受控服务器指令（仅管理员；只读/白名单/需审批，未列出一律拒绝）。

        Args:
            command(string): 要执行的服务器指令（不带前导斜杠），例如 weather clear 或 give @s bread 16
        """
        actor, err = self._authorize_tool(event, admin_only=True)
        if actor is None:
            return err
        assert self.policy_engine is not None and self.cfg is not None and self.link is not None
        raw = (command or "").strip()
        if raw.startswith("/"):
            raw = raw[1:].strip()
        if not raw:
            return "拒绝：命令为空"
        server_id = self.link.session.node_id if self.link.session is not None else ""
        decision = await self.policy_engine.evaluate(actor, raw, server_id)
        if decision.action == "execute":
            return await self._run_command(decision.canonical, actor)
        if decision.action == "deny":
            return f"拒绝：{decision.reason}"
        if decision.action == "need_approval":
            pending = decision.pending
            if pending is None or self.approval_channel is None or self.approval is None:
                return f"需要审批，但未能创建审批请求：{decision.reason}"
            delivered = await self.approval_channel.deliver(pending, decision.code)
            if not delivered:
                self.approval.cancel(pending)
                if self.audit is not None:
                    self.audit.write({"kind": "approval.delivery_failed", "request_id": pending.request_id})
                return "审批验证码发送失败，已取消本次请求（fail-closed）"
            if len(self._origin_sessions) > 256:
                self._origin_sessions.clear()
            self._origin_sessions[pending.request_id] = event.unified_msg_origin
            if self.audit is not None:
                self.audit.write(
                    {
                        "kind": "approval.prompted",
                        "request_id": pending.request_id,
                        "channel": pending.channel,
                        "admin": pending.admin_name,
                    }
                )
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
        return f"拒绝：未知决策 {decision.action}"

    # ------------------------------------------------------------------ L1 character tools (MCC embodiment)
    @staticmethod
    def _actor_label(actor: Actor, event: AstrMessageEvent) -> str:
        return actor.name or actor.mc_name or str(event.get_sender_name() or "") or actor.user_id

    def _authorize_character_tool(self, event: AstrMessageEvent) -> tuple[Actor | None, str]:
        actor, err = self._authorize_tool(event)
        if actor is None:
            return None, err
        if self.cfg is None or not self.cfg.features.embodiment or self.character is None:
            return None, "角色控制未启用：features.embodiment=false，或本机 MCC 桥接未配置/未就绪"
        return actor, ""

    @filter.llm_tool(name="mc_character_status")
    async def mc_character_status(self, event: AstrMessageEvent) -> str:
        """查询你自己在 Minecraft 里操控的角色（MCC 角色）的状态：是否在线、角色名、坐标、维度、血量、饥饿、模式、当前任务。

        这是你在游戏中的角色视角（mcc_status 是服务器管理视角，两者不同）。
        """
        actor, err = self._authorize_character_tool(event)
        if actor is None:
            return err
        assert self.character is not None
        return _clean(await self.character.status_text())

    @filter.llm_tool(name="mc_character_inventory")
    async def mc_character_inventory(self, event: AstrMessageEvent) -> str:
        """查看你自己在 Minecraft 里操控的角色背包里的物品和当前选中的快捷栏槽位。"""
        actor, err = self._authorize_character_tool(event)
        if actor is None:
            return err
        assert self.character is not None
        return _clean(await self.character.inventory_text())

    @filter.llm_tool(name="mc_character_say")
    async def mc_character_say(self, event: AstrMessageEvent, message: str = "") -> str:
        """让游戏中的自己（角色）在 Minecraft 公屏说一句话，服务器里的玩家都能看到。

        Args:
            message(string): 要在 MC 公屏说出的内容（单行）。
        """
        actor, err = self._authorize_character_tool(event)
        if actor is None:
            return err
        assert self.character is not None
        label = self._actor_label(actor, event)
        return _clean(await self.character.say(message, actor_name=label), 400)

    @filter.llm_tool(name="mc_character_go")
    async def mc_character_go(
        self, event: AstrMessageEvent, player: str = "", x: str = "", y: str = "", z: str = ""
    ) -> str:
        """让游戏中的自己（角色）自动寻路移动到某个在线玩家身边，或移动到指定坐标。

        任务在后台执行：开始后先简短回应对方，到达、失败或超时会另发 [MC Agent] 角色任务 通知。
        一次只能进行一个角色任务；需要停下时用 mc_character_stop。

        Args:
            player(string): 目标在线玩家名（与 x/y/z 二选一）。
            x(string): 目标坐标 X（与 player 二选一，x/y/z 必须同时提供）。
            y(string): 目标坐标 Y。
            z(string): 目标坐标 Z。
        """
        actor, err = self._authorize_character_tool(event)
        if actor is None:
            return err
        assert self.character is not None
        coords_raw = [(x or "").strip(), (y or "").strip(), (z or "").strip()]
        coords: tuple[str, str, str] | None = None
        if any(coords_raw):
            if not all(coords_raw):
                return "拒绝：坐标需要同时提供 x、y、z"
            coords = (coords_raw[0], coords_raw[1], coords_raw[2])
        label = self._actor_label(actor, event)
        result = await self.character.start_go(
            actor_name=label,
            target_player=player,
            coords=coords,
            origin=event.unified_msg_origin,
        )
        return _clean(result.message, 500)

    @filter.llm_tool(name="mc_character_follow")
    async def mc_character_follow(self, event: AstrMessageEvent, player: str = "") -> str:
        """让游戏中的自己（角色）跟随着指定的在线玩家，直到被叫停（mc_character_stop）或达到最长时长自动结束。

        Args:
            player(string): 要跟随的在线玩家名。
        """
        actor, err = self._authorize_character_tool(event)
        if actor is None:
            return err
        assert self.character is not None
        label = self._actor_label(actor, event)
        result = await self.character.start_follow(
            actor_name=label, player=player, origin=event.unified_msg_origin
        )
        return _clean(result.message, 500)

    @filter.llm_tool(name="mc_character_stop")
    async def mc_character_stop(self, event: AstrMessageEvent) -> str:
        """叫停游戏中的自己（角色）当前正在进行的任务（前往或跟随）。"""
        actor, err = self._authorize_character_tool(event)
        if actor is None:
            return err
        assert self.character is not None
        label = self._actor_label(actor, event)
        return _clean(await self.character.stop(actor_name=label), 500)

    @filter.llm_tool(name="mc_character_respawn")
    async def mc_character_respawn(self, event: AstrMessageEvent) -> str:
        """让游戏中已死亡的自己（角色）在重生点复活。角色不会自动复活：死亡后先调用本工具，再移动。"""
        actor, err = self._authorize_character_tool(event)
        if actor is None:
            return err
        assert self.character is not None
        label = self._actor_label(actor, event)
        return _clean(await self.character.respawn(actor_name=label), 500)
