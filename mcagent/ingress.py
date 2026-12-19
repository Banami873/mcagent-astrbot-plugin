"""Adapter traffic routing: LLM vs ops vs drop (G6, strict separation).

An adapter may belong to both ``llm`` and ``ops`` (e.g. mono's QQ bot is also
where the owner replies to approvals). In that case only real ops traffic
(admin commands, approval codes, bind commands, ``#mc`` bridge messages) is
consumed; every other message keeps flowing to the normal LLM chat pipeline.
"""

from __future__ import annotations

from .approval import CROCKFORD, normalize_code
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

    def is_llm(self, adapter_id: str | None) -> bool:
        """True when the adapter may use mcagent's LLM tools (ops+llm overlap allowed)."""

        return bool(adapter_id) and adapter_id in self.llm

    def is_ops(self, adapter_id: str | None) -> bool:
        return bool(adapter_id) and adapter_id in self.ops


BIND_USAGE = "用法：/mc bind <MC玩家名>"
_MC_NAME_RE = __import__("re").compile(r"^[A-Za-z0-9_]{1,16}$")


def is_admin_command(text: str) -> bool:
    parts = (text or "").strip().split()
    return bool(parts) and parts[0].lstrip("/").lower() == "mcagent"


def has_bridge_trigger(text: str, trigger: str) -> bool:
    """True when ``text`` is ``<trigger><whitespace><non-empty body>``."""

    stripped = (text or "").strip()
    if not trigger or not stripped.startswith(trigger):
        return False
    rest = stripped[len(trigger):]
    return bool(rest) and rest[0].isspace() and bool(rest.strip())


def _is_code_like(text: str, code_length: int) -> bool:
    code = normalize_code(text)
    return code_length > 0 and len(code) == code_length and all(ch in CROCKFORD for ch in code)


def ops_private_route(text: str, *, is_admin: bool, code_length: int) -> str:
    """Route a private message on an ops adapter.

    Returns ``admin_command`` / ``approval`` / ``pass``. ``pass`` means "not
    ops traffic": leave the event alone so the normal LLM chat still answers
    (the same QQ bot may host mono). Non-admins never get approval handling.
    """

    if not is_admin:
        return "pass"
    if is_admin_command(text):
        return "admin_command"
    if _is_code_like(text, code_length):
        return "approval"
    return "pass"


def ops_group_route(text: str, *, is_admin: bool, trigger: str = "#mc") -> str:
    """Route a group message on an ops adapter.

    Returns ``admin_command`` / ``bind`` / ``bridge`` / ``pass``. Only the
    explicit commands/prefix are consumed; ordinary group chat still reaches
    the LLM (mono).
    """

    if is_admin and is_admin_command(text):
        return "admin_command"
    if parse_bind_command(text) is not None:
        return "bind"
    if has_bridge_trigger(text, trigger):
        return "bridge"
    return "pass"


def in_designated_group(group_id: str, configured_group_id: str) -> bool:
    """G02c: only the configured ops group may use group-side binding."""

    configured = str(configured_group_id or "").strip()
    return bool(configured) and str(group_id or "").strip() == configured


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


def handle_qq_bind(
    identity,
    adapter_id: str,
    user_id: str,
    text: str,
    privacy=None,
    *,
    candidates: list[str] | tuple[str, ...] | None = None,
    unified_uid: str = "",
) -> str | None:
    """Handle QQ-group self-service bind (G02c). Returns reply text, or None.

    With ``candidates``/``unified_uid`` the binding key is canonicalised the
    same way as the MC-side ``/mc bind <QQ>`` path, so one person's group-side
    and game-side bindings land on the same identity record.
    """

    arg = parse_bind_command(text)
    if arg is None:
        return None
    if not arg:
        return BIND_USAGE
    if candidates:
        key = identity.canonical_bind_key(adapter_id, candidates, unified_uid)
        outcome = identity.self_bind_candidates(adapter_id, candidates, arg, unified_uid)
    else:
        key = (adapter_id, user_id)
        outcome = identity.self_bind(adapter_id, user_id, arg)
    if outcome.kind == "created":
        if privacy is not None:
            privacy.on_binding_changed(key, still_bound=True)
        return f"已绑定角色：{outcome.mc_name}"
    if outcome.kind == "exists":
        return f"该角色已绑定：{outcome.mc_name}"
    if outcome.kind == "conflict":
        return "该角色已关联其他账号，请联系服主处理"
    return f"绑定失败：{outcome.message}"


def mc_bind_reply(outcome) -> str:
    """Private in-game reply for an ``identity.bind`` event (only to the player)."""

    if outcome.kind == "created":
        return f"[MC Agent] 绑定成功：{outcome.mc_name} 已关联到该 QQ"
    if outcome.kind == "exists":
        return f"[MC Agent] 该角色已绑定：{outcome.mc_name}"
    if outcome.kind == "conflict":
        return "[MC Agent] 绑定失败：该角色已关联其他账号，请联系服主处理"
    return f"[MC Agent] 绑定失败：{outcome.message}"
