"""AstrBot platform adapter for MC public chat (``mcagent_mc``).

AstrBot loads plugin modules before it instantiates configured platforms, so
the adapter class registers itself at import time. MC public-chat events are
committed here after the plugin's entry filter passes; replies go back through
the plugin-registered sender (the character's in-game public chat).
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, Awaitable, Callable
from uuid import uuid4

from astrbot.api.all import logger
from astrbot.api.event import MessageChain
from astrbot.api.message_components import Plain
from astrbot.api.platform import (
    AstrBotMessage,
    AstrMessageEvent,
    Group,
    MessageMember,
    MessageType,
    Platform,
    PlatformMetadata,
    register_platform_adapter,
)

from .config import MC_PLATFORM_ID
from .outbound import OutboundCoalescer, OutboundConfig

ChatSender = Callable[[str], Awaitable[Any]]

_sender: ChatSender | None = None
_platform: "MCChatPlatform | None" = None
_outbound_config: OutboundConfig | None = None


def set_outbound_config(config: OutboundConfig | None) -> None:
    global _outbound_config
    _outbound_config = config
    platform = _platform
    if platform is not None:
        platform.set_outbound_config(config)


def set_mc_chat_sender(sender: ChatSender | None) -> None:
    global _sender
    _sender = sender
    platform = _platform
    if platform is not None:
        platform.set_sender(sender)


def clear_mc_chat_sender(sender: ChatSender) -> None:
    global _sender
    if _sender == sender:
        _sender = None
    platform = _platform
    if platform is not None and getattr(platform, "_sender", None) == sender:
        platform.set_sender(None)


def current_mc_platform() -> "MCChatPlatform | None":
    return _platform


def attach_existing_platform(platform_manager: Any) -> bool:
    """热重载后把插件指回 AstrBot 里现存的 mcagent_mc 平台实例。"""

    global _platform
    if _platform is not None:
        return True
    insts = getattr(platform_manager, "platform_insts", None)
    if not isinstance(insts, list):
        return False
    for inst in insts:
        try:
            meta = inst.meta()
        except Exception:  # noqa: BLE001
            continue
        if str(getattr(meta, "name", "") or "") == MC_PLATFORM_ID:
            _platform = inst
            return True
    return False


def reset_mc_platform_state() -> None:
    global _sender, _platform, _outbound_config
    _sender = None
    _platform = None
    _outbound_config = None


def publish_mc_chat(
    *, server_id: str, server_name: str, player: str, text: str, followup: bool = False
) -> bool:
    platform = _platform
    if platform is None:
        return False
    return platform.publish(
        server_id=server_id, server_name=server_name, player=player, text=text, followup=followup
    )


def publish_mc_event(*, server_id: str, server_name: str, text: str, sender: str = "事件") -> bool:
    """把系统事件（任务做完/停下/失败）作为一条普通消息放进 MC 公屏会话，唤醒模型。"""

    platform = _platform
    if platform is None:
        return False
    return platform.publish_event(server_id=server_id, server_name=server_name, text=text, sender=sender)


def _safe_server_id(server: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]", "_", str(server or "").strip())
    return cleaned or "mc"


def session_id_for_server(server_id: str) -> str:
    """MC 公屏会话（mcagent_mc:GroupMessage:<id>）使用的会话 id，与公屏消息共用同一会话。"""

    return _safe_server_id(server_id)


class MCChatEvent(AstrMessageEvent):
    def __init__(self, platform: "MCChatPlatform", message: AstrBotMessage):
        super().__init__(message.message_str, message, platform.meta(), message.session_id)
        self._platform = platform

    async def send(self, message: MessageChain) -> None:
        await self._platform.deliver(self.session_id, message)
        await super().send(message)

    async def send_streaming(self, generator, use_fallback: bool = False) -> None:
        chunks: list[str] = []
        try:
            async for chain in generator:
                for item in getattr(chain, "chain", None) or []:
                    if isinstance(item, Plain) and item.text:
                        chunks.append(item.text)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[mcagent] MC 公屏流式回复读取失败：{exc}")
        text = "".join(chunks).strip()
        if text:
            await self.send(MessageChain([Plain(text)]))


class MCChatPlatform(Platform):
    def __init__(self, config: dict, platform_settings: dict, event_queue: asyncio.Queue):
        super().__init__(config, event_queue)
        global _platform
        self._closed = asyncio.Event()
        self._sender: ChatSender | None = None
        self._outbound_config = _outbound_config
        self._coalescer: OutboundCoalescer | None = (
            OutboundCoalescer(_outbound_config) if _outbound_config is not None else None
        )
        self._flush_tasks: dict[str, asyncio.Task] = {}
        self._turn_active = False
        self._metadata = PlatformMetadata(
            name=MC_PLATFORM_ID,
            description="MC Agent 公屏会话",
            id=str(config.get("id") or MC_PLATFORM_ID),
            adapter_display_name="MC Agent 公屏",
            support_streaming_message=False,
        )
        _platform = self

    def meta(self) -> PlatformMetadata:
        return self._metadata

    def set_sender(self, sender: ChatSender | None) -> None:
        self._sender = sender

    def set_outbound_config(self, config: OutboundConfig | None) -> None:
        self._outbound_config = config
        self._coalescer = OutboundCoalescer(config) if config is not None else None
        self._cancel_flush_tasks()

    def begin_turn(self) -> None:
        self._turn_active = True
        if self._coalescer is not None:
            self._coalescer.reset_turn()

    def end_turn(self) -> None:
        self._turn_active = False
        if self._coalescer is not None:
            self._coalescer.reset_turn()

    def _cancel_flush_tasks(self) -> None:
        for key in list(self._flush_tasks):
            task = self._flush_tasks.pop(key, None)
            if task is not None and not task.done():
                try:
                    current = asyncio.current_task()
                except RuntimeError:
                    current = None
                if task is not current:
                    task.cancel()

    async def flush_turn(self) -> None:
        coalescer = self._coalescer
        if coalescer is None:
            return
        for key in list(coalescer.pending_keys()):
            task = self._flush_tasks.pop(key, None)
            if task is not None and not task.done():
                try:
                    current = asyncio.current_task()
                except RuntimeError:
                    current = None
                if task is not current:
                    task.cancel()
            await self._flush_session(key)

    async def run(self) -> None:
        await self._closed.wait()

    async def terminate(self) -> None:
        global _platform
        self._closed.set()
        self._sender = None
        self._cancel_flush_tasks()
        self._turn_active = False
        if _platform is self:
            _platform = None

    def publish(self, *, server_id: str, server_name: str, player: str, text: str, followup: bool = False) -> bool:
        return self._commit(
            server_id=server_id, server_name=server_name, sender=player, text=text,
            extras={"mcagent_mc_followup": True} if followup else None,
        )

    def publish_event(self, *, server_id: str, server_name: str, text: str, sender: str = "事件") -> bool:
        body = str(text or "").strip()
        if not body:
            return False
        return self._commit(
            server_id=server_id, server_name=server_name, sender=sender, text=body,
            extras={"mcagent_mc_event": body, "mcagent_event_wake": True},
        )

    def _commit(
        self, *, server_id: str, server_name: str, sender: str, text: str, extras: dict[str, Any] | None = None
    ) -> bool:
        sid = _safe_server_id(server_id)
        label = str(server_name or "").strip() or sid
        sender_name = str(sender or "").strip()
        body = str(text or "")
        if not sender_name or not body:
            return False
        message = AstrBotMessage()
        message.type = MessageType.GROUP_MESSAGE
        message.self_id = self.meta().id
        message.session_id = sid
        message.message_id = uuid4().hex
        message.group = Group(sid, label)
        message.sender = MessageMember(sender_name, sender_name)
        message.message = [Plain(body)]
        message.message_str = body
        message.raw_message = {"server": label, "player_name": sender_name, "message": body}
        event = MCChatEvent(self, message)
        event.is_wake = True
        event.is_at_or_wake_command = True
        event.set_extra("mcagent_mc_server", label)
        for key, value in (extras or {}).items():
            event.set_extra(key, value)
        self.commit_event(event)
        return True

    async def deliver(self, session_id: str, message_chain: MessageChain) -> None:
        text = "\n".join(
            item.text for item in getattr(message_chain, "chain", None) or [] if isinstance(item, Plain)
        ).strip()
        if not text:
            return
        config = self._outbound_config
        coalescer = self._coalescer
        if config is None or not config.enabled or coalescer is None:
            await self._send_text(text)
            return
        coalescer.add(session_id, text)
        window = float(config.coalesce_window_seconds)
        self._cancel_flush(session_id)
        if window <= 0:
            await self._flush_session(session_id)
            if not self._turn_active:
                coalescer.reset_turn(session_id)
            return
        self._flush_tasks[session_id] = asyncio.create_task(self._delayed_flush(session_id, window))

    def _cancel_flush(self, session_id: str) -> None:
        task = self._flush_tasks.pop(session_id, None)
        if task is not None and not task.done():
            try:
                current = asyncio.current_task()
            except RuntimeError:
                current = None
            if task is not current:
                task.cancel()

    async def _delayed_flush(self, session_id: str, window: float) -> None:
        try:
            await asyncio.sleep(window)
        except asyncio.CancelledError:
            return
        if self._turn_active:
            return
        await self._flush_session(session_id)
        if self._coalescer is not None and not self._turn_active:
            self._coalescer.reset_turn(session_id)

    async def _flush_session(self, session_id: str) -> None:
        coalescer = self._coalescer
        if coalescer is None or not coalescer.has_pending(session_id):
            return
        sender = self._sender or _sender
        if sender is None:
            coalescer.drain(session_id)
            logger.warning("[mcagent] MC 公屏平台没有可用的发言出口，回复未发送")
            return
        try:
            await coalescer.flush(session_id, sender)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[mcagent] MC 公屏回复发送失败：{exc}")

    async def _send_text(self, text: str) -> None:
        sender = self._sender or _sender
        if sender is None:
            logger.warning("[mcagent] MC 公屏平台没有可用的发言出口，回复未发送")
            return
        try:
            await sender(text)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[mcagent] MC 公屏回复发送失败：{exc}")

    async def send_by_session(self, session, message_chain: MessageChain) -> None:
        await self.deliver(session.session_id, message_chain)
        await super().send_by_session(session, message_chain)


def register_mc_platform() -> type:
    from astrbot.core.platform.register import platform_cls_map

    existing = platform_cls_map.get(MC_PLATFORM_ID)
    if existing is not None:
        return existing
    return register_platform_adapter(
        MC_PLATFORM_ID,
        "MC Agent 公屏会话",
        {"type": MC_PLATFORM_ID, "id": MC_PLATFORM_ID, "enable": False},
        adapter_display_name="MC Agent 公屏",
        support_streaming_message=False,
    )(MCChatPlatform)


register_mc_platform()
