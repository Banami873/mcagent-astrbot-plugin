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
