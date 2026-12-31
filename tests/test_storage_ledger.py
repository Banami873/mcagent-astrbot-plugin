"""仓储台账快照与客户端路由：快照新节渲染、未知/暂无、超时回退与只读路由路径。"""

import asyncio

from mcagent.player_client import McagentBodyClient
from mcagent.snapshot import SNAPSHOT_HEADER, _render_storage_ledger, collect_snapshot

CONNECTED = {
    "state": "connected",
    "connected": True,
    "username": "mono",
    "dead": False,
    "self": {
        "x": 1.0, "y": 64.0, "z": 2.0,
        "health": 20, "food": 20,
        "held": None,
    },
}


class LedgerClient:
    def __init__(self, items):
        self.items = items
        self.calls = []

    async def inventory(self):
        return {"items": [], "total_count": 0}

    async def l2_run(self, action, params=None, *, scope=None, timeout_ms=None, timeout=None):
        return {"ok": False, "reason": "observe_unavailable"}

    async def task_status(self):
        return {"runs": []}

    async def storage_ledger(self):
        self.calls.append(("storage_ledger",))
        if isinstance(self.items, Exception):
            raise self.items
        return {"items": self.items}


class LedgerSkills:
    def __init__(self, client):
        self.client = client
        self.tasks = None

    async def probe_status(self, timeout=1.0):
        return CONNECTED

    async def all_places(self):
        return []


def _run(coro):
    return asyncio.run(coro)


def test_render_storage_ledger_unknown_empty_and_entries():
    assert "未知" in _render_storage_ledger(None)
    assert "暂无" in _render_storage_ledger([])
    text = _render_storage_ledger([{
        "id": 1, "category": "wood", "label": "wood_chest",
        "x": 10, "y": 64, "z": -3,
        "lastSeenAt": "2026-12-31T13:20:00.000Z",
        "lastContents": {"oak_log": 12, "oak_planks": 4},
    }])
    assert "【仓储台账】" in text
    assert "wood_chest（木材）" in text
    assert "(10, 64, -3)" in text
    assert "oak_log×12" in text and "oak_planks×4" in text
    assert "2026-12-31 13:20" in text


def test_render_storage_ledger_truncates_entries_and_contents():
    items = [{
        "id": i, "category": "general", "label": f"chest{i}",
        "x": i, "y": 64, "z": 0, "lastSeenAt": None,
        "lastContents": {f"item{i}": 1 for i in range(8)},
    } for i in range(8)]
    text = _render_storage_ledger(items)
    assert "…共 8 个" in text
    assert "等 8 种" in text
    assert "chest6" not in text
    assert "内容未记录" in _render_storage_ledger([{
        "id": 1, "category": "general", "label": None, "x": 0, "y": 64, "z": 0, "lastSeenAt": None,
    }])


def test_collect_snapshot_includes_storage_ledger_section():
    client = LedgerClient([{
        "id": 1, "category": "food", "label": "food_chest",
        "x": 3, "y": 65, "z": 4,
        "lastSeenAt": "2026-12-31T13:20:00.000Z",
        "lastContents": {"bread": 8},
    }])
    skills = LedgerSkills(client)
    snapshot = _run(collect_snapshot(skills=skills, tasks=None, activity=""))
    assert snapshot.startswith(SNAPSHOT_HEADER)
    assert "【仓储台账】" in snapshot
    assert "food_chest（食物）" in snapshot and "bread×8" in snapshot
    assert ("storage_ledger",) in client.calls


def test_collect_snapshot_ledger_failure_writes_unknown():
    client = LedgerClient(RuntimeError("down"))
    snapshot = _run(collect_snapshot(skills=LedgerSkills(client), tasks=None, activity=""))
    assert "【仓储台账】" in snapshot
    assert "仓储台账：未知" in snapshot


def test_storage_ledger_client_route_path(monkeypatch):
    client = McagentBodyClient("http://127.0.0.1:8765")
    seen = []

    async def fake_request(method, path, payload=None, **kwargs):
        seen.append((method, path))
        return {"items": []}

    monkeypatch.setattr(client, "_request", fake_request)
    _run(client.storage_ledger())
    _run(client.storage_ledger("wood"))
    assert seen == [("GET", "/storage/ledger"), ("GET", "/storage/ledger?category=wood")]
