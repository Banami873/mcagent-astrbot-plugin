# 来源：Cogito 插件（https://github.com/Kitsunegami-HI/astrbot_plugin_cogito）
# 提交 12c227c24270b98f2918f9151843e3ac57bf75d0，Copyright (c) 2026 MagicFoxDemon，MIT 许可。
# 本项目改动：只借鉴其 link.py 中 Store 的 wakes 表与重试语义，改用本项目 StateStore 的 wake 表，
# 记录会话、来源、文本、回退信息与重试状态；不引入 Link 协议、客户端模组与游戏实例绑定。

"""待发唤醒的 SQLite 持久化队列（复用 ``mcagent.state.StateStore``）。

待发记录保存会话、来源、正文、任务回退信息、创建时间与重试状态；
发送成功或超过一天仍无法投递时由调用方删除并记审计。
"""

from __future__ import annotations

import json
from typing import Any

WAKE_RETRY_SECONDS = 30.0
WAKE_GIVE_UP_SECONDS = 86400.0


class WakeStore:
    def __init__(self, state: Any):
        self.state = state

    @staticmethod
    def _task_json(value: Any) -> str:
        if not isinstance(value, dict) or not value:
            return ""
        try:
            return json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            return ""

    @staticmethod
    def _task_dict(value: Any) -> dict[str, Any]:
        if not isinstance(value, str) or not value:
            return {}
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    @classmethod
    def _row(cls, row: Any) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "session": str(row["session"] or ""),
            "source": str(row["source"] or ""),
            "text": str(row["text"] or ""),
            "fallback": str(row["fallback"] or ""),
            "task": cls._task_dict(row["task"]),
            "created_at": float(row["created_at"] or 0.0),
            "attempts": int(row["attempts"] or 0),
            "retry_at": float(row["retry_at"] or 0.0),
            "last_error": str(row["last_error"] or ""),
        }

    def add(self, record: dict[str, Any], *, limit: int) -> dict[str, Any]:
        """写入一条待发唤醒；同一会话超过上限时丢弃最旧的。"""
        session = str(record.get("session") or "")
        source = str(record.get("source") or "task")
        text = str(record.get("text") or "")
        fallback = str(record.get("fallback") or "")
        task = self._task_json(record.get("task"))
        created_at = float(record.get("created_at") or 0.0)
        attempts = int(record.get("attempts") or 0)
        retry_at = float(record.get("retry_at") or 0.0)
        last_error = str(record.get("last_error") or "")
        with self.state.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO wake (session, source, text, fallback, task, created_at, attempts, retry_at, last_error) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (session, source, text, fallback, task, created_at, attempts, retry_at, last_error),
            )
            new_id = int(cur.lastrowid)
            conn.execute(
                "DELETE FROM wake WHERE session = ? AND id NOT IN "
                "(SELECT id FROM wake WHERE session = ? ORDER BY id DESC LIMIT ?)",
                (session, session, max(1, int(limit))),
            )
        return {
            "id": new_id,
            "session": session,
            "source": source,
            "text": text,
            "fallback": fallback,
            "task": self._task_dict(task),
            "created_at": created_at,
            "attempts": attempts,
            "retry_at": retry_at,
            "last_error": last_error,
        }

    def pending(self) -> list[dict[str, Any]]:
        rows = self.state.query("SELECT * FROM wake ORDER BY id")
        return [self._row(row) for row in rows]

    def drop(self, ids: list[int]) -> None:
        clean = [int(i) for i in ids if isinstance(i, int) or str(i).isdigit()]
        if not clean:
            return
        with self.state.transaction() as conn:
            conn.executemany("DELETE FROM wake WHERE id = ?", [(int(i),) for i in clean])

    def fail(self, ids: list[int], *, retry_at: float, error: str = "") -> None:
        clean = [int(i) for i in ids if isinstance(i, int) or str(i).isdigit()]
        if not clean:
            return
        note = str(error or "")[:200]
        with self.state.transaction() as conn:
            conn.executemany(
                "UPDATE wake SET attempts = attempts + 1, retry_at = ?, last_error = ? WHERE id = ?",
                [(float(retry_at), note, int(i)) for i in clean],
            )
