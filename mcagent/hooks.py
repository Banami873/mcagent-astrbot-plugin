"""Wired plugin hook adapters for :class:`ConversationService` (G02/G02a/G02b/G10).

``conversation.py`` keeps upstream plugins behind two optional hooks so the core
stays importable without AstrBot.  This module supplies the real implementations:

* ``LivingMemoryMemoryHook`` stores one deduped *public* MC chat experience in
  the installed ``astrbot_plugin_livingmemory`` through its own
  ``memory_engine.add_memory`` write path (the same call its External API uses),
  under the session's existing persona so normal recall can find it.  Nothing is
  copied from LivingMemory; the plugin instance is discovered lazily from
  AstrBot's registered stars and every failure stays fail-closed.
* ``CompanionParticipationHook`` looks up the installed
  ``astrbot_plugin_private_companion``.  Version 7.6.3 exposes no documented
  extension entry for injecting an MC public event as a group participation
  turn, and the plugin is not enabled in this environment, so the adapter
  reports unavailable instead of inventing a second persona or a parallel
  speech path.  When the plugin is enabled later, this is the single place to
  attach its public API.

Neither adapter decides approval, permission or platform I/O; they only turn
already-filtered events into memory writes / participation results.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, Callable

from .config import Config
from .conversation import (
    ConversationDecision,
    ConversationEvent,
    Experience,
    HookUnavailable,
)

LIVINGMEMORY_PLUGIN_ID = "astrbot_plugin_livingmemory"
COMPANION_PLUGIN_ID = "astrbot_plugin_private_companion"

_log = logging.getLogger(__name__)

_MAX_MEMORY_CHARS = 512
_DEFAULT_IMPORTANCE = 0.35


def find_activated_plugin(context: Any, plugin_id: str) -> Any | None:
    """Return the active plugin instance whose directory/name is ``plugin_id``.

    Matches only the exact plugin directory name or plugin name (never a
    substring), skips inactive entries, and never caches across reloads.
    """

    if context is None or not plugin_id:
        return None
    try:
        stars = context.get_all_stars()
    except Exception:  # noqa: BLE001 - host API absent (unit tests / old AstrBot)
        return None
    for star in stars or ():
        if not getattr(star, "activated", False):
            continue
        identifiers = {
            str(getattr(star, "root_dir_name", "") or ""),
            str(getattr(star, "name", "") or ""),
        }
        if plugin_id not in identifiers:
            continue
        instance = getattr(star, "star_cls", None)
        if instance is not None:
            return instance
    return None


def _config_persona_id(cfg: Any) -> str | None:
    """Read the default persona id from an AstrBot config mapping."""

    if not isinstance(cfg, Mapping):
        return None
    # AstrBot 4.30+: agent.config.persona.persona_id
    agent = cfg.get("agent")
    if isinstance(agent, Mapping):
        inner = agent.get("config")
        if isinstance(inner, Mapping):
            persona = inner.get("persona")
            if isinstance(persona, Mapping):
                raw = persona.get("persona_id")
                if raw is not None:
                    value = str(raw).strip()
                    if value and value != "[%None]":
                        return value
    # Older profiles / fallback: provider_settings.default_persona_id
    provider_settings = cfg.get("provider_settings")
    if isinstance(provider_settings, Mapping):
        raw = provider_settings.get("default_persona_id")
        if raw is not None:
            value = str(raw).strip()
            if value and value != "[%None]":
                return value
    return None


def resolve_default_persona_id(context: Any, umo: str = "") -> str | None:
    """Resolve the effective default persona id without binding to an event."""

    if context is None:
        return None
    try:
        cfg = context.get_config(umo) if umo else context.get_config()
    except Exception:  # noqa: BLE001
        try:
            cfg = context.get_config()
        except Exception:  # noqa: BLE001
            return None
    return _config_persona_id(cfg)


def bridge_group_origin(config: Config) -> str:
    """Return the unified message origin of the configured bridge QQ group."""

    group_id = str(getattr(getattr(config, "bridge", None), "ops_group_id", "") or "").strip()
    ops = list(getattr(getattr(config, "adapters", None), "ops", []) or [])
    if not group_id or len(ops) != 1:
        return ""
    return f"{ops[0]}:GroupMessage:{group_id}"


def format_experience_text(experience: Experience) -> str:
    """Render one public MC chat event as bounded, public-only memory text."""

    actor = str(experience.actor or "").strip() or "某玩家"
    server = str(experience.server_id or "").strip() or "mc"
    text = str(experience.text or "").strip()
    if not text:
        return ""
    return f"[MC公屏·{server}] {actor}：{text}"[:_MAX_MEMORY_CHARS]


def memory_guard_reason(config: Config, experience: Experience, content: str) -> str | None:
    """Return why a memory write must be skipped, or ``None`` to allow it."""

    guard = getattr(config, "memory_guard", None)
    if guard is None:
        return None
    server_id = str(experience.server_id or "").strip()
    isolated = {
        str(item).strip().casefold()
        for item in getattr(guard, "isolated_server_ids", []) or []
        if str(item).strip()
    }
    if server_id and server_id.casefold() in isolated:
        return f"isolated_server:{server_id}"
    actor = str(experience.actor or "").strip()
    accounts = {
        str(item).strip().casefold()
        for item in getattr(guard, "test_accounts", []) or []
        if str(item).strip()
    }
    if actor and actor.casefold() in accounts:
        return f"test_account:{actor}"
    haystack = content.casefold()
    for word in getattr(guard, "blocked_words", []) or []:
        needle = str(word).strip()
        if needle and needle.casefold() in haystack:
            return f"blocked_word:{needle}"
    return None


class LivingMemoryMemoryHook:
    """Write one public MC experience into LivingMemory's own memory engine."""

    def __init__(
        self,
        config: Config,
        resolve_context: Callable[[], Any],
        *,
        importance: float = _DEFAULT_IMPORTANCE,
    ):
        self.config = config
        self._resolve_context = resolve_context
        self.importance = float(importance)

    @staticmethod
    def _memory_engine(plugin: Any) -> Any | None:
        initializer = getattr(plugin, "initializer", None)
        engine = getattr(initializer, "memory_engine", None)
        if engine is not None:
            return engine
        handler = getattr(plugin, "event_handler", None)
        return getattr(handler, "memory_engine", None)

    def session_origin(self, experience: Experience) -> str:
        origin = bridge_group_origin(self.config)
        if origin:
            return origin
        server = str(experience.server_id or "").strip() or "unknown"
        return f"mcagent:MC:{server}"

    async def __call__(self, experience: Experience) -> bool:
        content = format_experience_text(experience)
        if not content:
            return False
        reason = memory_guard_reason(self.config, experience, content)
        if reason is not None:
            _log.info(
                "skip memory write (%s): event_key=%s server_id=%s actor=%s",
                reason,
                str(experience.event_key or ""),
                str(experience.server_id or ""),
                str(experience.actor or ""),
            )
            return False
        context = self._resolve_context()
        plugin = find_activated_plugin(context, LIVINGMEMORY_PLUGIN_ID)
        if plugin is None:
            raise HookUnavailable("livingmemory_not_loaded")
        engine = self._memory_engine(plugin)
        if engine is None or not callable(getattr(engine, "add_memory", None)):
            raise HookUnavailable("livingmemory_not_ready")
        origin = self.session_origin(experience)
        persona_id = resolve_default_persona_id(context, origin)
        if not persona_id:
            raise HookUnavailable("livingmemory_persona_unresolved")
        metadata = {
            "source": "mcagent",
            "mcagent_origin": "mc_public",
            "event_key": str(experience.event_key or ""),
            "server_id": str(experience.server_id or ""),
            "session_id": str(experience.session_id or ""),
            "actor": str(experience.actor or ""),
            "channel": "mc_public",
            "importance": self.importance,
            "visibility": "public",
        }
        await engine.add_memory(
            content,
            session_id=origin,
            persona_id=persona_id,
            importance=self.importance,
            metadata=metadata,
            visibility="public",
        )
        return True


class CompanionParticipationHook:
    """Participation hook placeholder bound to the installed companion plugin.

    private_companion 7.6.3's documented third-party API (``extension_api``) has
    no entry that injects an MC public message as a group participation turn;
    its group participation runs on real AstrBot group events and group whisper
    needs an existing group target session.  Without the plugin enabled (it is
    not in this environment) or a public MC entry, this hook reports
    unavailable instead of creating a second persona or a parallel speech path.
    """

    def __init__(self, config: Config, resolve_context: Callable[[], Any]):
        self.config = config
        self._resolve_context = resolve_context

    async def __call__(
        self, event: ConversationEvent, decision: ConversationDecision
    ) -> str | None:
        context = self._resolve_context()
        plugin = find_activated_plugin(context, COMPANION_PLUGIN_ID)
        if plugin is None:
            raise HookUnavailable("companion_not_enabled")
        api = getattr(plugin, "extension_api", None)
        if api is None or not callable(getattr(api, "capabilities", None)):
            raise HookUnavailable("companion_api_unavailable")
        # No documented MC participation entry exists in the public API yet.
        raise HookUnavailable("companion_no_mc_participation_api")
