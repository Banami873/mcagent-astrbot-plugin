import sqlite3

import pytest

from mcagent.state import SCHEMA_VERSION, StateStore


EXPECTED_TABLES = {
    "binding_version",
    "consent",
    "usage",
    "approval",
    "snapshot",
    "experience",
    "task",
    "wake",
}


def test_new_store_creates_schema_and_sets_version(tmp_path):
    path = tmp_path / "mono-a.sqlite3"
    store = StateStore(path)
    try:
        rows = store.query("SELECT name FROM sqlite_master WHERE type='table'")
        tables = {row["name"] for row in rows}
        assert EXPECTED_TABLES <= tables
        version = store.query("PRAGMA user_version")[0][0]
        assert version == SCHEMA_VERSION
    finally:
        store.close()


def test_reopen_keeps_existing_rows(tmp_path):
    path = tmp_path / "mono-a.sqlite3"
    store = StateStore(path)
    with store.transaction() as conn:
        conn.execute(
            "INSERT INTO binding_version (adapter_id, user_id, version, bound, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            ("ops-1", "alex", 2, 1, 1000.0),
        )
    store.close()

    reopened = StateStore(path)
    try:
        rows = reopened.query(
            "SELECT version, bound FROM binding_version WHERE adapter_id=? AND user_id=?",
            ("ops-1", "alex"),
        )
        assert len(rows) == 1
        assert rows[0]["version"] == 2 and rows[0]["bound"] == 1
        assert reopened.query("PRAGMA user_version")[0][0] == SCHEMA_VERSION
    finally:
        reopened.close()


def test_upgrades_unversioned_schema_to_current_version(tmp_path):
    path = tmp_path / "mono-a.sqlite3"
    legacy = sqlite3.connect(str(path))
    legacy.executescript(
        """
        CREATE TABLE binding_version (
            adapter_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            version INTEGER NOT NULL,
            bound INTEGER NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY (adapter_id, user_id)
        );
        CREATE TABLE consent (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            owner_adapter TEXT NOT NULL,
            owner_user TEXT NOT NULL,
            item_ref TEXT NOT NULL,
            audience_kind TEXT NOT NULL,
            audience_id TEXT NOT NULL,
            binding_version INTEGER NOT NULL,
            created_at REAL NOT NULL,
            revoked_at REAL
        );
        INSERT INTO consent
            (owner_adapter, owner_user, item_ref, audience_kind, audience_id, binding_version, created_at)
        VALUES ('ops-1', 'alex', 'alex:depart_time', 'qq_private', 'ops-1:alex', 1, 1000.0);
        """
    )
    legacy.commit()
    legacy.close()

    store = StateStore(path)
    try:
        version = store.query("PRAGMA user_version")[0][0]
        assert version == SCHEMA_VERSION
        rows = store.query("SELECT item_ref FROM consent WHERE owner_user='alex'")
        assert [row["item_ref"] for row in rows] == ["alex:depart_time"]
        names = {row["name"] for row in store.query("SELECT name FROM sqlite_master WHERE type='table'")}
        assert EXPECTED_TABLES <= names
    finally:
        store.close()


def test_upgrade_v5_approval_adds_attempts_column(tmp_path):
    path = tmp_path / "mono-a.sqlite3"
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE approval (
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
        );
        PRAGMA user_version = 5;
        """
    )
    conn.commit()
    conn.close()
    store = StateStore(path)
    try:
        cols = {row["name"] for row in store.query("PRAGMA table_info(approval)")}
        assert "attempts" in cols
        assert store.query("PRAGMA user_version")[0][0] == SCHEMA_VERSION
    finally:
        store.close()


def test_newer_schema_version_is_rejected(tmp_path):
    path = tmp_path / "mono-a.sqlite3"
    conn = sqlite3.connect(str(path))
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    conn.commit()
    conn.close()
    with pytest.raises(RuntimeError, match="unsupported state schema version"):
        StateStore(path)


def test_transaction_rolls_back_on_error(tmp_path):
    store = StateStore(tmp_path / "mono-a.sqlite3")
    try:
        with pytest.raises(RuntimeError):
            with store.transaction() as conn:
                conn.execute(
                    "INSERT INTO binding_version (adapter_id, user_id, version, bound, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    ("ops-1", "alex", 1, 1, 1000.0),
                )
                raise RuntimeError("boom")
        assert store.query("SELECT * FROM binding_version") == []
    finally:
        store.close()


def test_query_returns_rows_with_named_columns(tmp_path):
    store = StateStore(tmp_path / "mono-a.sqlite3")
    try:
        with store.transaction() as conn:
            conn.execute(
                "INSERT INTO task (task_id, source, goal, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("char-1", "user", "walk", "pending", 1.0, 1.0),
            )
        rows = store.query("SELECT task_id, goal, status FROM task WHERE task_id=?", ("char-1",))
        assert len(rows) == 1
        assert rows[0]["task_id"] == "char-1"
        assert rows[0]["goal"] == "walk"
        assert rows[0]["status"] == "pending"
    finally:
        store.close()
