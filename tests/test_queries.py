import asyncio

from mcagent.queries import QueryService


class FakeLink:
    def __init__(self, connected=True, players=None, detail=None):
        self.connected = connected
        self.players = players or []
        self.detail = detail or {}

    def is_connected(self):
        return self.connected

    async def request(self, method, params=None, timeout=None):
        if method == "players.list":
            return {"players": self.players}
        if method == "player.get":
            name = (params or {}).get("player")
            if name not in self.detail:
                from mcagent.link.server import LinkRemoteError
                raise LinkRemoteError(-32004, "player not found", {"reason": "player_not_found"})
            return self.detail[name]
        if method == "status.get":
            return {"server_name": "测试服", "mc_version": "26.3", "players_online": len(self.players),
                    "max_players": 20, "tps": 20.0, "node_id": "mc-main", "bots": ["mono"]}
        raise AssertionError(method)


def players():
    return [
        {"name": "Alice", "is_bot": False, "ping": 12, "dimension": "minecraft:overworld"},
        {"name": "mono", "is_bot": True, "ping": 5, "dimension": "minecraft:overworld"},
        {"name": "Bob", "is_bot": False, "ping": 30, "dimension": "minecraft:overworld"},
    ]


def detail(name, secret=False):
    data = {
        "name": name, "is_bot": name == "mono", "health": 20.0, "food": 18,
        "game_mode": "survival", "dimension": "minecraft:overworld",
        "position": {"x": 123.5, "y": 64.0, "z": -456.5},
        "inventory": [{"item": "minecraft:diamond", "count": 2}],
    }
    return data


def test_public_list_counts_players_and_mono_separately():
    svc = QueryService(FakeLink(players=players()))
    result = asyncio.run(svc.players_public())
    assert result["total"] == 3
    assert result["real_players"] == 2
    assert result["mono_players"] == 1
    names = {p["name"]: p for p in result["players"]}
    assert names["mono"]["is_bot"] is True and names["Alice"]["is_bot"] is False
    # public listing carries no coordinates/inventory
    for p in result["players"]:
        assert "position" not in p and "inventory" not in p


def test_unauthorized_detail_omits_private_fields_and_text():
    link = FakeLink(players=players(), detail={"Alice": detail("Alice"), "mono": detail("mono")})
    svc = QueryService(link)
    # ordinary viewer asks about another player
    res = asyncio.run(svc.player_detail("Alice", viewer_role="member", viewer_names=["Bob"]))
    assert res["found"] is True and res["name"] == "Alice"
    dumped = str(res)
    assert "123.5" not in dumped and "-456.5" not in dumped and "diamond" not in dumped
    assert "position" not in res and "inventory" not in res
    # self view and admin view include details
    own = asyncio.run(svc.player_detail("Alice", viewer_role="member", viewer_names=["Alice"]))
    assert own["position"]["x"] == 123.5 and own["inventory"][0]["item"] == "minecraft:diamond"
    adm = asyncio.run(svc.player_detail("Alice", viewer_role="admin", viewer_names=[]))
    assert adm["position"]["x"] == 123.5


def test_offline_or_disconnected_reports_unknown_not_snapshot():
    link = FakeLink(players=[], detail={})
    svc = QueryService(link)
    res = asyncio.run(svc.player_detail("Ghost", viewer_role="admin"))
    assert res["found"] is False and "不在线" in res["note"]
    assert "position" not in res and "inventory" not in res
    link2 = FakeLink(connected=False)
    svc2 = QueryService(link2)
    status = asyncio.run(svc2.status_public())
    assert status["connected"] is False and "未知" in status["note"]
    # mono going offline does not block querying players
    link3 = FakeLink(players=[p for p in players() if p["name"] != "mono"])
    svc3 = QueryService(link3)
    got = asyncio.run(svc3.players_public())
    assert got["total"] == 2 and got["mono_players"] == 0
