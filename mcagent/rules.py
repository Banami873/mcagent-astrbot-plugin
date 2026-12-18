"""Command normalisation, tokenisation and tier classification (whitelist).

The same ``command-policy.json`` is loaded by the mod guard. Classification is
based on the parsed command path (literal prefix tokens), never on naive string
splitting of the whole command.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

TIER_ORDER = {"T0": 0, "T1": 1, "T2": 2, "T3": 3}
STRICTNESS = {"T0": 0, "T1": 1, "T2": 2, "T3": 3}


class CommandFormatError(ValueError):
    """Raised when a command cannot be normalised safely."""


@dataclass(frozen=True)
class Classification:
    tier: str | None
    reason: str
    entry: dict[str, Any] | None
    path: tuple[str, ...]
    tokens: tuple[str, ...]
    canonical: str
    denied: bool = False

    @property
    def allowed(self) -> bool:
        return self.tier in {"T0", "T1", "T2"} and not self.denied

    @property
    def needs_ai(self) -> bool:
        return bool(self.entry and self.entry.get("ai_review"))


def tokenize(command: str) -> list[str]:
    """Split a command into tokens, honouring double/single quotes."""

    tokens: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    escaped = False
    has_token = False
    for ch in command:
        if quote:
            if escaped:
                buf.append(ch)
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            else:
                buf.append(ch)
            continue
        if ch in ("'", '"'):
            quote = ch
            has_token = True
            continue
        if ch.isspace():
            if has_token:
                tokens.append("".join(buf))
                buf = []
                has_token = False
            continue
        buf.append(ch)
        has_token = True
    if quote:
        raise CommandFormatError("引号未闭合")
    if escaped:
        buf.append("\\")
    if has_token:
        tokens.append("".join(buf))
    return tokens


def _quote_token(token: str) -> str:
    if token == "":
        return '""'
    if re.search(r"[\s\"'\\]", token):
        return '"' + token.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return token


def normalize_command(raw: str, max_length: int = 256) -> str:
    if not isinstance(raw, str):
        raise CommandFormatError("命令必须是字符串")
    text = raw.strip()
    while text.startswith("/"):
        text = text[1:].lstrip()
    if not text:
        raise CommandFormatError("命令为空")
    if len(text) > max_length:
        raise CommandFormatError(f"命令过长（上限 {max_length} 字符）")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise CommandFormatError("命令包含控制字符")
    tokens = tokenize(text)
    if not tokens:
        raise CommandFormatError("命令为空")
    return " ".join(_quote_token(tok) for tok in tokens)


def _literal_equal(token: str, literal: str) -> bool:
    value = token.lower()
    if value.startswith("minecraft:"):
        value = value[len("minecraft:") :]
    return value == literal.lower()


def _strip_ns(token: str) -> str:
    value = token.lower()
    if value.startswith("minecraft:"):
        value = value[len("minecraft:") :]
    return value


class CommandPolicy:
    def __init__(self, data: dict[str, Any]):
        if not isinstance(data, dict) or "tiers" not in data:
            raise ValueError("command policy must be an object with 'tiers'")
        self.version = int(data.get("version", 1))
        self.max_command_length = int(data.get("max_command_length", 256))
        self.deny_if_contains = [str(x).lower() for x in data.get("deny_if_contains", [])]
        self.entries: list[tuple[str, dict[str, Any], tuple[str, ...]]] = []
        for tier, items in (data.get("tiers") or {}).items():
            if tier not in TIER_ORDER:
                raise ValueError(f"unknown tier: {tier}")
            for entry in items or []:
                path = tuple(str(p).lower() for p in entry.get("path") or [])
                if not path:
                    raise ValueError(f"entry without path in {tier}")
                self.entries.append((tier, dict(entry), path))
        # longest path first, then stricter tier first
        self.entries.sort(key=lambda item: (-len(item[2]), -STRICTNESS[item[0]]))

    @classmethod
    def load(cls, path: str | Path) -> "CommandPolicy":
        with open(path, "r", encoding="utf-8") as fh:
            return cls(json.load(fh))

    def classify(self, raw: str) -> Classification:
        canonical = normalize_command(raw, self.max_command_length)
        tokens = tuple(tokenize(canonical))
        lowered = canonical.lower()
        for bad in self.deny_if_contains:
            if bad in lowered:
                return Classification(
                    tier=None,
                    reason=f"命令包含禁止片段：{bad}",
                    entry=None,
                    path=(),
                    tokens=tokens,
                    canonical=canonical,
                    denied=True,
                )

        for tier, entry, path in self.entries:
            if len(tokens) < len(path):
                continue
            if not all(_literal_equal(tokens[i], path[i]) for i in range(len(path))):
                continue
            if tier == "T3":
                return Classification(
                    tier="T3", reason="T3 命令永不允许走 LLM 链路", entry=entry,
                    path=path, tokens=tokens, canonical=canonical,
                )
            problem = self._check_constraints(tokens, path, entry)
            if problem:
                return Classification(
                    tier=None, reason=problem, entry=entry, path=path,
                    tokens=tokens, canonical=canonical, denied=True,
                )
            return Classification(
                tier=tier, reason="matched policy entry", entry=entry, path=path,
                tokens=tokens, canonical=canonical,
            )

        return Classification(
            tier=None, reason="命令不在白名单中（默认拒绝）", entry=None,
            path=(), tokens=tokens, canonical=canonical, denied=True,
        )

    def _check_constraints(self, tokens: tuple[str, ...], path: tuple[str, ...], entry: dict) -> str | None:
        constraints = entry.get("constraints") or {}
        args = entry.get("args") or {}
        rest = tokens[len(path):]

        if constraints.get("allow_components") is False:
            if any(ch in tok for tok in rest for ch in "{}[]"):
                return "该命令禁止携带 NBT/组件/选择器参数"

        if constraints.get("targets") == "self_only":
            if not rest or rest[0].lower() != "@s":
                return "目标只能是 @s（自己）"

        if "max_count" in constraints:
            max_count = int(constraints["max_count"])
            # give <targets> <item> [count]
            count_tok = rest[2] if len(rest) >= 3 else None
            if count_tok is not None:
                if not count_tok.isdigit():
                    return "数量参数必须是正整数"
                count = int(count_tok)
                if count < 1 or count > max_count:
                    return f"数量超出上限（≤ {max_count}）"
            if len(rest) > 3:
                return "参数过多"

        for arg_name, spec in args.items():
            if arg_name == "duration":
                if rest:
                    tok = rest[0]
                    if not tok.isdigit():
                        return "duration 必须是整数"
                    value = int(tok)
                    if value < 1 or value > int(spec.get("max", 600)):
                        return f"duration 超出上限（≤ {spec.get('max', 600)}）"
        if args and len(rest) > len(args):
            return "参数过多"
        return None


def command_path_tokens(tokens: tuple[str, ...], path: tuple[str, ...]) -> tuple[str, ...]:
    """Literal path with namespace stripped (used for hashing and audit)."""

    return tuple(_strip_ns(tok) for tok in path)
