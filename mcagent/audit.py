"""Append-only JSONL audit log with redaction."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SENSITIVE_KEYS = {"token", "code", "authorization", "password", "secret", "api_key"}


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if str(key).lower() in SENSITIVE_KEYS:
                out[key] = "[REDACTED]"
            else:
                out[key] = redact(item)
        return out
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


class AuditLog:
    def __init__(self, directory: str | Path, enabled: bool = True, retention_days: int = 30):
        self.directory = Path(directory)
        self.enabled = enabled
        self.retention_days = retention_days

    def _file(self) -> Path:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return self.directory / f"audit-{day}.jsonl"

    def write(self, record: dict[str, Any]) -> None:
        if not self.enabled:
            return
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            payload = {"ts": int(time.time() * 1000), **redact(record)}
            with open(self._file(), "a", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except OSError:
            # auditing must never break the request path
            pass

    def cleanup(self) -> None:
        if not self.enabled or not self.directory.exists():
            return
        cutoff = time.time() - self.retention_days * 86400
        for path in self.directory.glob("audit-*.jsonl"):
            try:
                if os.path.getmtime(path) < cutoff:
                    path.unlink()
            except OSError:
                pass
