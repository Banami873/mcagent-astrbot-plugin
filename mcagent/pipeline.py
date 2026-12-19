"""Policy pipeline: identity -> rules (T0-T3) -> small AI (T1 grey) -> approval."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from .approval import ApprovalManager, Pending
from .audit import AuditLog
from .config import Config
from .identity import Actor, IdentityService
from .rules import Classification, CommandFormatError, CommandPolicy
from .small_ai import SmallAI


@dataclass
class Decision:
    action: str  # execute | deny | need_approval
    tier: str | None
    reason: str
    canonical: str
    classification: Classification | None = None
    pending: Pending | None = None
    trace_id: str = ""
    code: str = ""  # plain code only for immediate delivery; never logged

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "tier": self.tier,
            "reason": self.reason,
            "canonical": self.canonical,
            "request_id": self.pending.request_id if self.pending else "",
        }


class PolicyEngine:
    def __init__(
        self,
        config: Config,
        policy: CommandPolicy,
        approval: ApprovalManager,
        identity: IdentityService,
        small_ai: SmallAI,
        audit: AuditLog,
    ):
        self.config = config
        self.policy = policy
        self.approval = approval
        self.identity = identity
        self.small_ai = small_ai
        self.audit = audit

    async def evaluate(self, actor: Actor, raw_command: str, server_id: str) -> Decision:
        trace_id = uuid.uuid4().hex
        base = {"trace_id": trace_id, "actor": actor.to_dict(), "server_id": server_id}

        def finish(
            action: str,
            reason: str,
            tier: str | None = None,
            cls: Classification | None = None,
            pending: Pending | None = None,
            code: str = "",
            ai: dict | None = None,
        ) -> Decision:
            self.audit.write(
                {
                    **base,
                    "kind": "policy.decision",
                    "command": cls.canonical if cls else str(raw_command)[:256],
                    "tier": tier,
                    "rule": (cls.reason if cls else ""),
                    "ai": ai or {},
                    "decision": action,
                    "reason": reason,
                    "request_id": pending.request_id if pending else "",
                }
            )
            return Decision(action, tier, reason, cls.canonical if cls else "", cls, pending, trace_id, code)

        if actor.role != "admin":
            return finish("deny", "只有管理员可以使用服务器指令")

        try:
            cls = self.policy.classify(raw_command)
        except CommandFormatError as exc:
            return finish("deny", f"命令格式不合法：{exc}")

        if not cls.allowed:
            return finish("deny", cls.reason, cls.tier, cls)

        if cls.tier == "T0":
            return finish("execute", "T0 只读命令直接放行", "T0", cls)

        if cls.tier == "T1":
            if not cls.needs_ai:
                return finish("execute", "T1 白名单直接放行", "T1", cls)
            verdict = await self.small_ai.review(cls.canonical, cls.entry or {})
            ai_info = {"verdict": verdict.verdict or "unavailable", "reason": verdict.reason}
            if verdict.verdict == "allow":
                return finish("execute", f"小 AI 放行：{verdict.reason}", "T1", cls, ai=ai_info)
            if verdict.verdict == "deny":
                return finish("deny", f"小 AI 拒绝：{verdict.reason}", "T1", cls, ai=ai_info)
            if verdict.verdict == "need_approval":
                return self._need_approval(actor, cls, server_id, base, "小 AI 要求审批", ai_info, finish)
            action = self.config.approval.ai_unavailable_action
            if action == "need_approval":
                return self._need_approval(
                    actor, cls, server_id, base, f"小 AI 不可用（{verdict.reason}）→ 转审批", ai_info, finish
                )
            return finish("deny", f"小 AI 不可用（{verdict.reason}）→ 拒绝", "T1", cls, ai=ai_info)

        if cls.tier == "T2":
            return self._need_approval(actor, cls, server_id, base, "T2 命令需要管理员审批", {}, finish)

        return finish("deny", "未知等级", cls.tier, cls)

    def _need_approval(self, actor, cls, server_id, base, reason, ai_info, finish) -> Decision:
        if not self.config.features.approval:
            return finish("deny", "审批功能已关闭", cls.tier, cls, ai=ai_info)
        # 配置了 owner_name 时，唯一审批人是服主，发起人只记入 requester；
        # 未配置时保留旧行为（由申请人自己的 ops 身份审批），兼容既有部署与测试。
        owner_name = (self.config.owner_name or "").strip()
        approver_name = owner_name or actor.name
        requester = actor.name if owner_name else ""
        ops_identity = self.identity.ops_identity(approver_name)
        if ops_identity is None and not owner_name:
            return finish(
                "deny",
                "管理员尚未绑定 ops 适配器身份，无法私聊发送验证码（fail-closed）",
                cls.tier,
                cls,
                ai=ai_info,
            )
        pending, code = self.approval.create(
            admin_name=approver_name,
            # 服主未绑定 QQ 身份时只走 MC 内审批通道，身份留空使 QQ 通道投递失败。
            ops_identity=ops_identity or ("", ""),
            server_id=server_id,
            command=cls.canonical,
            tier=cls.tier or "T2",
            requester=requester,
        )
        self.audit.write(
            {
                **base,
                "kind": "approval.created",
                "request_id": pending.request_id,
                "tier": cls.tier,
                "command": cls.canonical,
                "expires_in": self.config.approval.ttl_seconds,
                "approver": approver_name,
                "requester": requester,
            }
        )
        return finish("need_approval", reason, cls.tier, cls, pending, code, ai_info)
