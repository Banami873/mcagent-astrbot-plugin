"""Single orchestration path for approval requests (M01–M03, G11).

Entry points (LLM tool, intercepted MC command, QQ code reply, MC approve/reply)
only parse their own input and call this service. Creating a request, choosing
the sole approver (already fixed by ``pipeline.py``), delivering to channels,
consuming a decision and claiming the one execution slot live here — never in
``main.py`` and never split across handlers.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from .approval import ApprovalManager, Pending, ReplyResult
from .audit import AuditLog
from .config import Config
from .identity import Actor
from .pipeline import Decision, PolicyEngine


@dataclass
class RequestOutcome:
    action: str  # execute | deny | need_approval
    reason: str
    canonical: str = ""
    tier: str | None = None
    pending: Pending | None = None
    delivered: bool = False
    delivery_failed: bool = False
    decision: Decision | None = None


@dataclass
class DecisionOutcome:
    result: ReplyResult
    execution_text: str = ""


class ApprovalFlow:
    def __init__(
        self,
        *,
        config: Config,
        policy_engine: PolicyEngine,
        approval: ApprovalManager,
        channel: Any,
        audit: AuditLog,
        execute_command: Callable[[str, Actor, dict | None, str], Awaitable[str]],
        notify_origin: Callable[[str, str], Awaitable[None]] | None = None,
        clock: Callable[[], float] = time.time,
        max_origins: int = 256,
    ):
        self.config = config
        self.policy_engine = policy_engine
        self.approval = approval
        self.channel = channel
        self.audit = audit
        self.execute_command = execute_command
        self.notify_origin = notify_origin
        self.clock = clock
        self.max_origins = max_origins
        self._origins: dict[str, str] = {}

    # ------------------------------------------------------------------ request side
    async def request(
        self,
        actor: Actor,
        raw_command: str,
        *,
        server_id: str = "",
        proxy: str = "",
        origin_umo: str = "",
        origin: str = "",
    ) -> RequestOutcome:
        decision = await self.policy_engine.evaluate(actor, raw_command, server_id, proxy=proxy)
        base = RequestOutcome(
            action=decision.action,
            reason=decision.reason,
            canonical=decision.canonical,
            tier=decision.tier,
            decision=decision,
        )
        if decision.action != "need_approval" or decision.pending is None:
            return base

        pending = decision.pending
        base.pending = pending
        delivered = await self.channel.deliver(pending, decision.code)
        if not delivered:
            self.approval.cancel(pending)
            self.audit.write(
                {
                    "kind": "approval.delivery_failed",
                    "request_id": pending.request_id,
                    "origin": origin or "approval",
                    "approver": pending.approver,
                    "requester": pending.requester,
                }
            )
            return RequestOutcome(
                action="deny",
                reason="审批验证码发送失败，已取消本次请求（fail-closed）",
                canonical=decision.canonical,
                tier=decision.tier,
                pending=pending,
                delivered=False,
                delivery_failed=True,
                decision=decision,
            )

        if origin_umo:
            if len(self._origins) >= self.max_origins:
                self._origins.clear()
            self._origins[pending.request_id] = origin_umo
        base.delivered = True
        self.audit.write(
            {
                "kind": "approval.prompted",
                "request_id": pending.request_id,
                "channel": pending.channel,
                "approver": pending.approver,
                "requester": pending.requester,
                "tier": pending.tier,
                "origin": origin,
            }
        )
        return base

    # ------------------------------------------------------------------ decision side
    async def decide_qq(
        self,
        adapter_id: str,
        user_id: str,
        text: str,
        admin_name: str | None,
        *,
        actor: dict | None = None,
    ) -> DecisionOutcome:
        result = self.approval.verify_reply(adapter_id, user_id, text, admin_name)
        if result.kind == "no_pending":
            return DecisionOutcome(result)
        self.audit.write(
            {
                "kind": "approval.reply",
                "request_id": result.pending.request_id if result.pending else "",
                "result": result.kind,
                "actor": actor or {"name": admin_name or ""},
                "channel": "qq_private",
            }
        )
        if result.kind == "consumed" and result.pending is not None:
            return DecisionOutcome(result, await self.execute_approved(result.pending))
        return DecisionOutcome(result)

    async def decide_mc(self, request_id: str, decision: str, actor_name: str | None) -> DecisionOutcome:
        result = self.approval.decide_mc(request_id, decision, actor_name)
        self.audit.write(
            {
                "kind": "approval.reply.mc",
                "request_id": request_id,
                "actor": actor_name or "",
                "result": result.kind,
            }
        )
        if result.kind == "approved" and result.pending is not None:
            return DecisionOutcome(result, await self.execute_approved(result.pending))
        return DecisionOutcome(result)

    async def execute_approved(self, pending: Pending) -> str:
        self.audit.write(
            {
                "kind": "approval.consumed",
                "request_id": pending.request_id,
                "approver": pending.approver,
                "requester": pending.requester,
                "command": pending.command,
            }
        )
        if not self.approval.claim_execution(pending.request_id):
            return f"请求 {pending.request_id}：已处理或不可再次执行"
        actor = Actor(
            adapter_id=pending.admin_identity[0] or "mc",
            user_id=pending.admin_identity[1] or pending.admin_name,
            role="admin",
            name=pending.admin_name,
            mc_name="",
        )
        proof = {
            "channel": pending.channel,
            "request_id": pending.request_id,
            "admin": pending.admin_name,
            "command_hash": pending.command_hash,
            "approved_at": int(self.clock()),
        }
        execution_key = self.approval.execution_key(pending.request_id)
        text = await self.execute_command(pending.command, actor, proof, execution_key)
        status = "unknown" if text.startswith("结果未知") else ("done" if text.startswith("已执行") else "failed")
        self.approval.finish_execution(pending.request_id, status, text[:180])
        umo = self._origins.pop(pending.request_id, "")
        if umo and self.notify_origin is not None:
            await self.notify_origin(umo, f"[MC Agent] 审批请求 {pending.request_id} 已确认：{text}")
        return f"请求 {pending.request_id}：{text}"
