"""Adapter traffic routing: LLM vs ops vs drop (G6, strict separation)."""

from __future__ import annotations

from .config import AdaptersConfig


class TrafficRouter:
    def __init__(self, adapters: AdaptersConfig):
        self.llm = set(adapters.llm)
        self.ops = set(adapters.ops)

    def classify(self, adapter_id: str | None) -> str:
        """Return 'llm', 'ops' or 'drop'. Unknown adapters are dropped (fail-closed)."""

        if not adapter_id:
            return "drop"
        if adapter_id in self.ops:
            return "ops"
        if adapter_id in self.llm:
            return "llm"
        return "drop"


BIND_USAGE = "用法：/mc bind <MC玩家名>"
_MC_NAME_RE = __import__("re").compile(r"^[A-Za-z0-9_]{1,16}$")


def parse_bind_command(text: str) -> str | None:
    """Return the MC name argument for ``/mc bind <name>``; None if not a bind command.

    Returns "" when the command shape is right but arguments are missing/extra.
    """

    parts = (text or "").strip().split()
    if len(parts) < 2 or parts[0].lower() != "/mc" or parts[1].lower() != "bind":
        return None
    if len(parts) != 3:
        return ""
    return parts[2]


def handle_qq_bind(identity, adapter_id: str, user_id: str, text: str, privacy=None) -> str | None:
    """Handle QQ-group self-service bind (G02c). Returns reply text, or None."""

    arg = parse_bind_command(text)
    if arg is None:
        return None
    if not arg:
        return BIND_USAGE
    outcome = identity.self_bind(adapter_id, user_id, arg)
    if outcome.kind == "created":
        if privacy is not None:
            privacy.on_binding_changed((adapter_id, user_id), still_bound=True)
        return f"已绑定角色：{outcome.mc_name}"
    if outcome.kind == "exists":
        return f"该角色已绑定：{outcome.mc_name}"
    if outcome.kind == "conflict":
        return "该角色已关联其他账号，请联系服主处理"
    return f"绑定失败：{outcome.message}"
