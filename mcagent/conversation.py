"""Conversation routing and privacy gate (G02 / G02a / G02b / G10).

This module receives already-parsed real events from the bridge / AstrBot
entry points, applies the audience privacy filter *before* anything becomes
model input, and decides whether private memory recall may stay enabled.

Design limits (see ARCHITECTURE.md):
  * no second persona, and no full transcript copy — only a bounded dedupe ring
    of event keys plus a single verifiable ``Experience`` per public MC event;
  * upstream companion / LivingMemory plugins are reached through optional
    injected hooks; when a hook is missing or fails, normal forwarding and
    approval keep working and no public chat is dumped into the model;
  * when the audience cannot be determined, or the privacy store is missing,
    only public items pass and private recall is disabled (fail-closed).
"""

from __future__ import annotations

import inspect
import re
import time
from dataclasses import dataclass, replace
from typing import Any, Awaitable, Callable, Iterable

from .bridge import sanitize_text
from .config import Config
from .identity import IdentityService
from .privacy import Audience, ConsentStore, Item

KIND_MC_PUBLIC = "mc_public"
KIND_QQ_GROUP = "qq_group"
KIND_QQ_PRIVATE = "qq_private"

TARGET_MC_SAY = "mc_say"
TARGET_QQ_SESSION = "qq_session"
TARGET_NONE = "none"

_DEDUPE_LIMIT = 512
_MAX_MODEL_INPUT_CHARS = 2000

# LivingMemory (astrbot_plugin_livingmemory 2.18.1) injects recalled memories
# into ``extra_user_content_parts`` wrapped in these markers. Upstream has no
# item-level audience filter, so when private recall is not allowed we strip
# the blocks before the request reaches the model.
_MEMORY_BLOCK_RE = re.compile(r"<RAG-Faiss-Memory>.*?</RAG-Faiss-Memory>", re.DOTALL)


@dataclass(frozen=True)
class ConversationEvent:
    """A single real event after the transport layer has parsed it.

    ``event_id`` (or ``origin_event_id`` for a forwarded copy) is the stable,
    producer-namespaced identity used for dedupe. Text is never used as the
    dedupe key: two players may legitimately say the same thing.
    """

    kind: str
    text: str
    event_id: str = ""
    origin_event_id: str = ""
    session_id: str = ""
    adapter_id: str = ""
    sender_id: str = ""
    sender_name: str = ""
    group_id: str = ""
    server_id: str = ""
    player_name: str = ""
    is_self: bool = False

    def dedupe_key(self) -> str:
        """Return the stable event key, or "" when none was provided."""

        key = str(self.event_id or "").strip()
        if key:
            return key
        return str(self.origin_event_id or "").strip()

    def viewer(self) -> tuple[str, str]:
        if self.kind == KIND_MC_PUBLIC:
            return ("mc", self.player_name or self.sender_id)
        return (self.adapter_id, self.sender_id)

    @classmethod
    def from_mc_chat(cls, data: dict[str, Any]) -> "ConversationEvent":
        """Convert a mod ``chat`` event payload into a conversation event."""

        server_id = str(data.get("server_id", "") or "")
        session = str(data.get("session", "") or "")
        raw_id = data.get("event_id")
        if raw_id is None or str(raw_id).strip() == "":
            event_id = ""
        else:
            event_id = f"mc:{server_id}:{session}:{raw_id}"
        player = str(data.get("player_name", "") or "")
        return cls(
            kind=KIND_MC_PUBLIC,
            text=str(data.get("message", "") or ""),
            event_id=event_id,
            session_id=session,
            sender_id=player,
            sender_name=player,
            server_id=server_id,
            player_name=player,
            is_self=bool(data.get("is_bot")),
        )


@dataclass(frozen=True)
class RecallPolicy:
    allow_private: bool
    reason: str


class HookUnavailable(RuntimeError):
    """A wired hook adapter's upstream plugin is absent or not ready.

    ``ConversationService`` maps this to the ``unavailable`` state instead of
    ``error`` so a missing optional plugin does not look like a crash.
    """


@dataclass(frozen=True)
class Experience:
    """One verifiable public game event, deduped across original/forward copy."""

    event_key: str
    kind: str
    server_id: str
    session_id: str
    actor: str
    text: str
    timestamp: float


@dataclass(frozen=True)
class ConversationDecision:
    accepted: bool
    reason: str
    event_key: str = ""
    audience: Audience | None = None
    visible_items: tuple[Item, ...] = ()
    model_input: str = ""
    recall: RecallPolicy | None = None
    output_target: str = TARGET_NONE
    experience: Experience | None = None
    reply: str | None = None
    participation: str = "skipped"
    memory: str = "skipped"


ParticipationHook = Callable[[ConversationEvent, ConversationDecision], Awaitable[str | None]]
MemoryHook = Callable[[Experience], Awaitable[None]]


def resolve_audience(event: ConversationEvent) -> Audience | None:
    """Resolve the actual audience of an event; unknown returns ``None``."""

    if event.kind == KIND_MC_PUBLIC:
        return Audience("mc_public", "")
    if event.kind == KIND_QQ_GROUP:
        group_id = str(event.group_id or "").strip()
        return Audience("qq_group", group_id) if group_id else None
    if event.kind == KIND_QQ_PRIVATE:
        adapter_id = str(event.adapter_id or "").strip()
        user_id = str(event.sender_id or "").strip()
        if adapter_id and user_id:
            return Audience("qq_private", f"{adapter_id}:{user_id}")
        return None
    return None


def strip_memory_blocks(text: str) -> str:
    """Remove LivingMemory injection blocks from one text fragment."""

    if not isinstance(text, str):
        return text
    return _MEMORY_BLOCK_RE.sub("", text).strip()


def apply_recall_policy(req: Any, policy: RecallPolicy | bool) -> int:
    """Strip LivingMemory injections from a provider request when needed.

    Returns the number of request fields that contained a removed block.
    Works on plain objects (``system_prompt`` / ``prompt`` /
    ``extra_user_content_parts`` with a ``text`` attribute) so core modules stay
    importable without AstrBot.
    """

    allow_private = policy.allow_private if isinstance(policy, RecallPolicy) else bool(policy)
    if allow_private:
        return 0
    changed = 0
    for attr in ("system_prompt", "prompt"):
        value = getattr(req, attr, None)
        if isinstance(value, str) and _MEMORY_BLOCK_RE.search(value):
            try:
                setattr(req, attr, strip_memory_blocks(value))
                changed += 1
            except Exception:  # noqa: BLE001 - best effort on host objects
                pass
    parts = getattr(req, "extra_user_content_parts", None)
    if isinstance(parts, list):
        kept: list[Any] = []
        removed_any = False
        for part in parts:
            text = getattr(part, "text", None)
            if isinstance(text, str) and _MEMORY_BLOCK_RE.search(text):
                cleaned = strip_memory_blocks(text)
                removed_any = True
                changed += 1
                if not cleaned:
                    continue
                try:
                    part.text = cleaned
                except Exception:  # noqa: BLE001
                    pass
            kept.append(part)
        if removed_any:
            try:
                parts[:] = kept
            except Exception:  # noqa: BLE001
                pass
    return changed


class ConversationService:
    def __init__(
        self,
        config: Config,
        identity: IdentityService | None,
        privacy: ConsentStore | None = None,
        *,
        clock: Callable[[], float] = time.time,
        dedupe_limit: int = _DEDUPE_LIMIT,
        participation_hook: ParticipationHook | None = None,
        memory_hook: MemoryHook | None = None,
    ):
        self.config = config
        self.identity = identity
        self.privacy = privacy
        self.clock = clock
        self.dedupe_limit = max(1, int(dedupe_limit))
        self.participation_hook = participation_hook
        self.memory_hook = memory_hook
        # Keys only (no message text, no transcript): bounded dedupe ring.
        self._seen: dict[str, float] = {}

    # ------------------------------------------------------------------ dedupe
    def _remember_key(self, key: str) -> bool:
        if not key:
            return True
        if key in self._seen:
            return False
        self._seen[key] = self.clock()
        if len(self._seen) > self.dedupe_limit:
            oldest = next(iter(self._seen))
            self._seen.pop(oldest, None)
        return True

    # ------------------------------------------------------------------ recall
    def recall_for(
        self,
        kind: str,
        *,
        adapter_id: str = "",
        user_id: str = "",
        group_id: str = "",
    ) -> RecallPolicy:
        """Decide whether private memory recall may stay enabled for an audience.

        LivingMemory cannot filter individual memories by consent audience, so
        private recall is only allowed for a verified private QQ conversation
        whose sender has a valid binding and whose consent store is available.
        Every public/unknown audience is fail-closed.
        """

        if self.privacy is None:
            return RecallPolicy(False, "privacy_unavailable")
        if kind == KIND_QQ_PRIVATE:
            if not (self.identity is not None and adapter_id and user_id):
                return RecallPolicy(False, "audience_unknown")
            try:
                actor = self.identity.resolve(adapter_id, user_id)
            except Exception:  # noqa: BLE001
                actor = None
            bound = bool(actor and actor.role in {"admin", "member"} and (actor.mc_name or actor.mc_names))
            if not bound:
                return RecallPolicy(False, "unbound_private")
            return RecallPolicy(True, "verified_private")
        if kind == KIND_QQ_GROUP:
            if not str(group_id or "").strip():
                return RecallPolicy(False, "audience_unknown")
            return RecallPolicy(False, "public_audience")
        if kind == KIND_MC_PUBLIC:
            return RecallPolicy(False, "public_audience")
        return RecallPolicy(False, "audience_unknown")

    def recall_for_event(
        self, event: ConversationEvent, audience: Audience | None = None
    ) -> RecallPolicy:
        actual = resolve_audience(event) if audience is None else audience
        if actual is None or not actual.valid():
            return RecallPolicy(False, "audience_unknown")
        if event.kind == KIND_QQ_PRIVATE:
            user_id = str(event.sender_id or "").strip()
            adapter_id = str(event.adapter_id or "").strip()
            return self.recall_for(
                KIND_QQ_PRIVATE, adapter_id=adapter_id, user_id=user_id
            )
        return self.recall_for(event.kind, group_id=str(event.group_id or ""))

    # ------------------------------------------------------------------ filtering
    def _filter_items(
        self,
        items: Iterable[Item] | None,
        event: ConversationEvent,
        audience: Audience | None,
    ) -> tuple[Item, ...]:
        candidates = tuple(items or ())
        if not candidates:
            return ()
        if self.privacy is None or audience is None or not audience.valid():
            return tuple(item for item in candidates if item.public)
        try:
            viewer = event.viewer()
            visible = list(self.privacy.filter_items(candidates, viewer, audience))
            if event.kind == KIND_MC_PUBLIC:
                forwarded_group = str(self.config.bridge.ops_group_id or "").strip()
                if forwarded_group:
                    # MC public chat is also forwarded to the bridge group:
                    # private items must be allowed for *both* audiences.
                    visible = list(
                        self.privacy.filter_items(
                            visible, viewer, Audience("qq_group", forwarded_group)
                        )
                    )
            return tuple(visible)
        except Exception:  # noqa: BLE001 - privacy failures fail closed
            return tuple(item for item in candidates if item.public)

    @staticmethod
    def _build_model_input(clean_text: str, visible_items: tuple[Item, ...]) -> str:
        lines = [clean_text]
        for item in visible_items:
            text = sanitize_text(str(item.text or ""), 256)
            if not text:
                continue
            ref = sanitize_text(str(item.ref or ""), 64)
            lines.append(f"[{ref}] {text}" if ref else text)
        joined = "\n".join(lines)
        if len(joined) > _MAX_MODEL_INPUT_CHARS:
            joined = joined[: _MAX_MODEL_INPUT_CHARS - 1] + "…"
        return joined

    @staticmethod
    def _output_target(kind: str) -> str:
        if kind == KIND_MC_PUBLIC:
            return TARGET_MC_SAY
        if kind in {KIND_QQ_GROUP, KIND_QQ_PRIVATE}:
            return TARGET_QQ_SESSION
        return TARGET_NONE

    @staticmethod
    def _reject(reason: str, event_key: str) -> ConversationDecision:
        return ConversationDecision(accepted=False, reason=reason, event_key=event_key)

    # ------------------------------------------------------------------ decide
    def decide(
        self,
        event: ConversationEvent,
        items: Iterable[Item] | None = None,
    ) -> ConversationDecision:
        """Dedupe, privacy-filter and decide output/recall. No hooks called."""

        if not isinstance(event, ConversationEvent):
            return self._reject("invalid", "")
        key = event.dedupe_key()
        if event.is_self:
            return self._reject("self", key)
        clean = sanitize_text(str(event.text or ""), self.config.limits.chat_max_length)
        if not clean:
            return self._reject("empty", key)
        if not self._remember_key(key):
            return self._reject("duplicate", key)

        audience = resolve_audience(event)
        visible = self._filter_items(items, event, audience)
        recall = self.recall_for_event(event, audience)
        model_input = self._build_model_input(clean, visible)
        output_target = self._output_target(event.kind)

        experience = None
        if event.kind == KIND_MC_PUBLIC and key:
            experience = Experience(
                event_key=key,
                kind=event.kind,
                server_id=event.server_id,
                session_id=event.session_id,
                actor=event.player_name or event.sender_name,
                text=clean,
                timestamp=self.clock(),
            )
        return ConversationDecision(
            accepted=True,
            reason="ok",
            event_key=key,
            audience=audience,
            visible_items=visible,
            model_input=model_input,
            recall=recall,
            output_target=output_target,
            experience=experience,
        )

    # ------------------------------------------------------------------ ingest (hooks)
    @staticmethod
    async def _call_hook(func: Callable[..., Any], *args: Any) -> Any:
        result = func(*args)
        if inspect.isawaitable(result):
            return await result
        return result

    async def ingest(
        self,
        event: ConversationEvent,
        items: Iterable[Item] | None = None,
        *,
        via: str = "astrbot",
    ) -> ConversationDecision:
        """Run ``decide`` then hand a filtered event to optional hooks.

        ``via`` records where the event came from. ``astrbot`` QQ events are
        already handled by AstrBot's native chat pipeline, so the companion
        hook is not called again (no duplicate turn). MC public events need the
        companion hook because the native pipeline does not see them.
        """

        decision = self.decide(event, items)
        if not decision.accepted:
            return decision

        memory_state = "skipped"
        if decision.experience is not None:
            if self.memory_hook is None:
                memory_state = "unavailable"
            else:
                try:
                    stored = await self._call_hook(self.memory_hook, decision.experience)
                    memory_state = "skipped" if stored is False else "remembered"
                except HookUnavailable:
                    memory_state = "unavailable"
                except Exception:  # noqa: BLE001
                    memory_state = "error"

        participation = "native"
        reply: str | None = None
        if event.kind == KIND_MC_PUBLIC:
            if self.participation_hook is None:
                participation = "unavailable"
            else:
                try:
                    response = await self._call_hook(
                        self.participation_hook, event, decision
                    )
                    if isinstance(response, str) and response.strip():
                        reply = response.strip()
                        participation = "replied"
                    else:
                        participation = "skipped"
                except HookUnavailable:
                    participation = "unavailable"
                except Exception:  # noqa: BLE001 - adapter failure never breaks forwarding
                    participation = "error"
        return replace(
            decision,
            reply=reply,
            participation=participation,
            memory=memory_state,
        )
