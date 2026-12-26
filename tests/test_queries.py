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


def test_format_status_marks_bot_as_own_character():
    from mcagent.queries import format_status_for_llm

    raw = {
        "node_id": "mc-isolated-test", "server_name": "隔离测试服", "mc_version": "26.3",
        "mod_version": "0.1.0", "uptime_seconds": 120, "players_online": 2,
        "max_players": 8, "tps": 20.0, "bots": ["Mono_official"],
    }
    text = format_status_for_llm(raw)
    assert "你自己在游戏中的角色：Mono_official" in text
    assert "不是假人" in text and "不是其他玩家" in text
    raw["bots"] = []
    assert "当前不在线" in format_status_for_llm(raw)


def test_format_players_marks_self_without_calling_it_dummy():
    from mcagent.queries import format_players_for_llm

    text = format_players_for_llm({"players": players()})
    mono_line = next(line for line in text.splitlines() if "mono" in line)
    assert "你自己在游戏中的角色" in mono_line and "不是假人" in mono_line
    alice_line = next(line for line in text.splitlines() if "Alice" in line)
    assert "真人玩家" in alice_line and "你自己" not in alice_line
    assert "没有玩家在线" in format_players_for_llm({"players": []})


def test_format_player_detail_adds_self_note_only_for_bot():
    from mcagent.queries import format_player_for_llm

    own = format_player_for_llm(detail("mono"))
    assert own.startswith("注意：mono 是你自己在游戏中的角色")
    assert "不是假人" in own and '"health": 20.0' in own
    other = format_player_for_llm(detail("Alice"))
    assert "你自己" not in other and other.startswith("{")


def test_format_players_shows_positions_when_present():
    from mcagent.queries import format_players_for_llm, format_position

    text = format_players_for_llm({"players": [
        {"name": "Mono", "is_bot": True, "position": {"x": 1.0, "y": 64.0, "z": 2.5}},
        {"name": "Alice", "is_bot": False},
    ]})
    mono_line = next(line for line in text.splitlines() if "Mono" in line)
    assert "位置=(1.00, 64.00, 2.50)" in mono_line
    alice_line = next(line for line in text.splitlines() if "Alice" in line)
    assert "位置=" not in alice_line
    assert format_position({"x": 1, "y": 2, "z": 3}) == "(1.00, 2.00, 3.00)"
    assert format_position(None) == ""
    assert format_position({"x": "bad", "y": 2, "z": 3}) == ""
