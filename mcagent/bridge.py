"""QQ <-> MC chat bridge (ops traffic only)."""

from __future__ import annotations

import re
import time
import uuid
from typing import Any, Awaitable, Callable

from .audit import AuditLog
from .config import Config
from .identity import IdentityService
from .ratelimit import RateLimiter

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def sanitize_text(text: str, max_length: int = 256) -> str:
    if not isinstance(text, str):
        return ""
    text = text.replace("§", "")
    text = text.replace("\r", " ").replace("\n", " ")
    text = _CONTROL_RE.sub("", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_length:
        text = text[: max(1, max_length - 1)] + "…"
    return text


class Bridge:
    def __init__(
        self,
        config: Config,
        identity: IdentityService,
        link: Any,
        audit: AuditLog,
        send_to_ops_group: Callable[[str], Awaitable[None]],
        clock: Callable[[], float] = time.monotonic,
    ):
        self.config = config
        self.identity = identity
        self.link = link
        self.audit = audit
        self.send_to_ops_group = send_to_ops_group
        self.mc_to_qq = RateLimiter(config.limits.mc_to_qq_rate, clock)
        self.qq_to_mc = RateLimiter(config.limits.qq_to_mc_rate, clock)

    # ------------------------------------------------------------------ MC -> QQ
    async def on_mc_chat(self, data: dict[str, Any]) -> None:
        if not self.config.features.bridge:
            return
        if data.get("is_bot"):
            return
        player = sanitize_text(str(data.get("player_name", "")), 32)
        text = sanitize_text(str(data.get("message", "")), self.config.limits.chat_max_length)
        if not player or not text:
            return
        if not self.mc_to_qq.allow():
            self.audit.write({"event": "bridge.mc_to_qq.rate_limited", "player": player})
            return
        line = f"{self.config.bridge.mc_to_qq_prefix} {player}: {text}"
        try:
            await self.send_to_ops_group(line)
        except Exception as exc:  # noqa: BLE001 - adapter failures must not crash event loop
            self.audit.write({"event": "bridge.mc_to_qq.failed", "error": str(exc)[:200]})

    # ------------------------------------------------------------------ QQ -> MC
    async def on_qq_group_message(
        self,
        adapter_id: str,
        user_id: str,
        nickname: str,
        text: str,
        reply: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        if not self.config.features.bridge:
            return
        actor = self.identity.resolve(adapter_id, user_id, nickname)
        clean = sanitize_text(text, self.config.limits.chat_max_length)
        if not clean:
            return
        if actor.role == "unmapped" or not actor.mc_name:
            self.identity.note_unknown(adapter_id, user_id, nickname, clean)
            if reply:
                try:
                    await reply("你还没有绑定 MC 玩家名，暂时只能看不能发。")
                except Exception:  # noqa: BLE001
                    pass
            return
        if not self.qq_to_mc.allow():
            self.audit.write({"event": "bridge.qq_to_mc.rate_limited", "actor": actor.to_dict()})
            return
        line = f"{self.config.bridge.qq_to_mc_prefix} {actor.mc_name}: {clean}"
        try:
            await self.link.request(
                "chat.send",
                {"text": line, "idempotency_key": uuid.uuid4().hex},
                timeout=self.config.link.request_timeout_seconds,
            )
        except Exception as exc:  # noqa: BLE001
            self.audit.write(
                {"event": "bridge.qq_to_mc.failed", "actor": actor.to_dict(), "error": str(exc)[:200]}
            )
