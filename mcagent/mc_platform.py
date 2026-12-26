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

ChatSender = Callable[[str], Awaitable[Any]]

_sender: ChatSender | None = None
_platform: "MCChatPlatform | None" = None


def set_mc_chat_sender(sender: ChatSender | None) -> None:
    global _sender
    _sender = sender


def clear_mc_chat_sender(sender: ChatSender) -> None:
    global _sender
    if _sender == sender:
        _sender = None


def current_mc_platform() -> "MCChatPlatform | None":
    return _platform


def reset_mc_platform_state() -> None:
    global _sender, _platform
    _sender = None
    _platform = None


def publish_mc_chat(*, server_id: str, server_name: str, player: str, text: str) -> bool:
    platform = _platform
    if platform is None:
        return False
    return platform.publish(server_id=server_id, server_name=server_name, player=player, text=text)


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

    async def run(self) -> None:
        await self._closed.wait()

    async def terminate(self) -> None:
        global _platform
        self._closed.set()
        if _platform is self:
            _platform = None

    def publish(self, *, server_id: str, server_name: str, player: str, text: str) -> bool:
        sid = _safe_server_id(server_id)
        label = str(server_name or "").strip() or sid
        player_name = str(player or "").strip()
        body = str(text or "")
        if not player_name or not body:
            return False
        message = AstrBotMessage()
        message.type = MessageType.GROUP_MESSAGE
        message.self_id = self.meta().id
        message.session_id = sid
        message.message_id = uuid4().hex
        message.group = Group(sid, label)
        message.sender = MessageMember(player_name, player_name)
        message.message = [Plain(body)]
        message.message_str = body
        message.raw_message = {"server": label, "player_name": player_name, "message": body}
        event = MCChatEvent(self, message)
        event.is_wake = True
        event.is_at_or_wake_command = True
        event.set_extra("mcagent_mc_server", label)
        self.commit_event(event)
        return True

    async def deliver(self, session_id: str, message_chain: MessageChain) -> None:
        text = "\n".join(
            item.text for item in getattr(message_chain, "chain", None) or [] if isinstance(item, Plain)
        ).strip()
        if not text:
            return
        sender = _sender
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
