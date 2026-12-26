"""Approval delivery channels.

Two channels are delivered together by :class:`DualApprovalChannel`:
:class:`QQPrivateApprovalChannel` sends the verification code to the admin's
private chat on the ops adapter, and :class:`MCPrivateApprovalChannel` asks the
Fabric mod (``approval.prompt`` under ``approval.mc@1``) to whisper the prompt to
the verified owner in game. The owner can reply in Minecraft; the mod reports the
decision back as a private ``approval.reply`` event.
"""

from __future__ import annotations

from typing import Awaitable, Callable

from .approval import Pending, format_code


class QQPrivateApprovalChannel:
    """Deliver the approval code through the ops adapter's private chat."""

    name = "qq_private"

    def __init__(self, sender: Callable[[str, str, str], Awaitable[bool]]):
        self._sender = sender

    async def deliver(self, pending: Pending, code: str) -> bool:
        adapter_id, user_id = pending.admin_identity
        if not adapter_id or not user_id:
            # 服主未绑定 ops QQ 身份：QQ 通道不可用，交给 MC 内审批通道
            return False
        ttl = max(1, int(pending.expires_at - pending.created_at))
        requester = f"申请人：{pending.requester}\n" if pending.requester else ""
        text = (
            "【MC Agent 审批】\n"
            f"请求：{pending.command}\n"
            f"{requester}"
            f"验证码：{format_code(code)}\n"
            f"{ttl} 秒内回复本验证码确认；超时作废。\n"
            "其他文字不会影响本次审批（会当作普通聊天）。\n"
            "请勿把验证码转发给任何人。"
        )
        try:
            return bool(await self._sender(adapter_id, user_id, text))
        except Exception:  # noqa: BLE001 - delivery failure is reported as False (fail-closed)
            return False


class MCPrivateApprovalChannel:
    """Deliver the approval prompt privately in MC (only the owner can see it)."""

    name = "mc_private"

    def __init__(self, sender):
        self._sender = sender

    async def deliver(self, pending: Pending, code: str) -> bool:
        ttl = max(1, int(pending.expires_at - pending.created_at))
        requester = f"（申请人 {pending.requester}）" if pending.requester else ""
        text = (
            f"【MC Agent 审批】申请 {pending.request_id}：{pending.command}{requester}；"
            f"对象/参数 hash {pending.target_hash[:12] or '-'}；{ttl} 秒内有效。"
            "服主可用 /mc approve <申请号> 或 /mc reject <申请号> 处理。"
        )
        try:
            return bool(await self._sender(pending, text))
        except Exception:  # noqa: BLE001
            return False


class DualApprovalChannel:
    """Deliver the same request to several channels; one reachable side suffices."""

    name = "dual"

    def __init__(self, *channels):
        self.channels = list(channels)

    async def deliver(self, pending: Pending, code: str) -> bool:
        delivered = False
        for channel in self.channels:
            try:
                if await channel.deliver(pending, code):
                    delivered = True
            except Exception:  # noqa: BLE001
                continue
        return delivered
