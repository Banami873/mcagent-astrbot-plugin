"""Local SQLite state store: schema, versioned migrations, transactions, close.

Business modules own their own record rules; this module only owns storage
plumbing for ``mono-a.sqlite3``.

wake 表迁移语义参考 Cogito link.py 的 Store.wakes（提交 12c227c2，MIT，Copyright (c) 2026 MagicFoxDemon）。
"""

from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA_VERSION = 9

_MIGRATIONS: dict[int, list[str]] = {
    1: [
        """
        CREATE TABLE IF NOT EXISTS binding_version (
            adapter_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            version INTEGER NOT NULL,
            bound INTEGER NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY (adapter_id, user_id)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS consent (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            owner_adapter TEXT NOT NULL,
            owner_user TEXT NOT NULL,
            item_ref TEXT NOT NULL,
            audience_kind TEXT NOT NULL,
            audience_id TEXT NOT NULL,
            binding_version INTEGER NOT NULL,
            created_at REAL NOT NULL,
            revoked_at REAL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_consent_owner ON consent(owner_adapter, owner_user, item_ref)",
    ],
    2: [
        """
        CREATE TABLE IF NOT EXISTS usage (
            call_id TEXT PRIMARY KEY,
            day TEXT NOT NULL,
            category TEXT NOT NULL,
            system_tokens INTEGER NOT NULL DEFAULT 0,
            other_input_tokens INTEGER NOT NULL DEFAULT 0,
            history_tokens INTEGER NOT NULL DEFAULT 0,
            tools_tokens INTEGER NOT NULL DEFAULT 0,
            vision_tokens INTEGER NOT NULL DEFAULT 0,
            max_output_tokens INTEGER NOT NULL DEFAULT 0,
            reserved INTEGER NOT NULL,
            actual_input INTEGER,
            actual_output INTEGER,
            status TEXT NOT NULL DEFAULT 'reserved',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_usage_day ON usage(day, category)",
    ],
    3: [
        """
        CREATE TABLE IF NOT EXISTS approval (
            request_id TEXT PRIMARY KEY,
            admin_name TEXT NOT NULL,
            admin_adapter TEXT NOT NULL,
            admin_user TEXT NOT NULL,
            requester TEXT NOT NULL DEFAULT '',
            proxy TEXT NOT NULL DEFAULT '',
            server_id TEXT NOT NULL,
            command TEXT NOT NULL,
            command_hash TEXT NOT NULL,
            tier TEXT NOT NULL,
            target_hash TEXT NOT NULL DEFAULT '',
            code_hash TEXT NOT NULL,
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            state TEXT NOT NULL,
            channel TEXT NOT NULL,
            decided_channel TEXT NOT NULL DEFAULT '',
            decided_at REAL,
            execution_state TEXT NOT NULL DEFAULT 'none',
            execution_key TEXT NOT NULL DEFAULT '',
            result_summary TEXT NOT NULL DEFAULT ''
        )
        """,
    ],
    4: [
        """
        CREATE TABLE IF NOT EXISTS snapshot (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            server_id TEXT NOT NULL,
            version TEXT NOT NULL,
            mc_version TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL,
            payload TEXT NOT NULL DEFAULT '[]',
            note TEXT NOT NULL DEFAULT '',
            recorded_at REAL NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_snapshot_server ON snapshot(server_id, status)",
        """
        CREATE TABLE IF NOT EXISTS experience (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            module TEXT NOT NULL DEFAULT '',
            question TEXT NOT NULL DEFAULT '',
            answer TEXT NOT NULL,
            version TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'player',
            status TEXT NOT NULL DEFAULT 'pending',
            visibility TEXT NOT NULL DEFAULT 'public',
            evidence TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
        """,
    ],
    5: [
        """
        CREATE TABLE IF NOT EXISTS task (
            task_id TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            requester TEXT NOT NULL DEFAULT '',
            world TEXT NOT NULL DEFAULT '',
            dimension TEXT NOT NULL DEFAULT '',
            goal TEXT NOT NULL,
            action_scope TEXT NOT NULL DEFAULT '',
            quantity INTEGER NOT NULL DEFAULT 1,
            skill_version TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL,
            completed_count INTEGER NOT NULL DEFAULT 0,
            remaining_count INTEGER NOT NULL DEFAULT 0,
            reason TEXT NOT NULL DEFAULT '',
            evidence_ref TEXT NOT NULL DEFAULT '',
            last_verified_step TEXT NOT NULL DEFAULT '',
            intent_emitted INTEGER NOT NULL DEFAULT 0,
            stop_requested INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
        """,
    ],
    6: [
        "ALTER TABLE approval ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0",
    ],
    7: [
        # 兼容只迁移过部分表结构的旧库（任务表缺失时先按 v5 结构补齐，再加运行映射列）。
        """
        CREATE TABLE IF NOT EXISTS task (
            task_id TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            requester TEXT NOT NULL DEFAULT '',
            world TEXT NOT NULL DEFAULT '',
            dimension TEXT NOT NULL DEFAULT '',
            goal TEXT NOT NULL,
            action_scope TEXT NOT NULL DEFAULT '',
            quantity INTEGER NOT NULL DEFAULT 1,
            skill_version TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL,
            completed_count INTEGER NOT NULL DEFAULT 0,
            remaining_count INTEGER NOT NULL DEFAULT 0,
            reason TEXT NOT NULL DEFAULT '',
            evidence_ref TEXT NOT NULL DEFAULT '',
            last_verified_step TEXT NOT NULL DEFAULT '',
            intent_emitted INTEGER NOT NULL DEFAULT 0,
            stop_requested INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
        """,
        "ALTER TABLE task ADD COLUMN task_name TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE task ADD COLUMN task_params TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE task ADD COLUMN run_id TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE task ADD COLUMN run_status TEXT NOT NULL DEFAULT ''",
    ],
    8: [
        # 旧任务没有发起处（空串），按“没有发起处”处理，不补发通知。
        "ALTER TABLE task ADD COLUMN origin_kind TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE task ADD COLUMN origin_ref TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE task ADD COLUMN notified INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE task ADD COLUMN notify_detail TEXT NOT NULL DEFAULT ''",
    ],
    9: [
        """
        CREATE TABLE IF NOT EXISTS wake (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session TEXT NOT NULL,
            source TEXT NOT NULL,
            text TEXT NOT NULL,
            fallback TEXT NOT NULL DEFAULT '',
            task TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            retry_at REAL NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT ''
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_wake_session ON wake(session, id)",
    ],
}


class StateStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._migrate()

    def _migrate(self) -> None:
        cur = self._conn.execute("PRAGMA user_version")
        current = int(cur.fetchone()[0])
        if current > SCHEMA_VERSION:
            raise RuntimeError(f"unsupported state schema version {current}")
        for version in range(current + 1, SCHEMA_VERSION + 1):
            with self._conn:
                for statement in _MIGRATIONS.get(version, []):
                    self._conn.execute(statement)
                self._conn.execute(f"PRAGMA user_version = {version}")

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute(sql, params).fetchall())

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def now() -> float:
    return time.time()
