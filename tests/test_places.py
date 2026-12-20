"""登记地点（mc_place 工具 + 技能层 place.* 链路）测试。

覆盖：动态地点与静态配置合并、list/add/update/remove、省略坐标取角色当前位置、
普通成员与管理员权限边界、静态配置地点被管理员覆盖、commission 使用动态地点。
"""

import asyncio
from types import SimpleNamespace

from test_wake_flow import FakeEvent, _load_plugin_main

from astrbot.api.event import filter as _filter  # noqa: F401  (触发插件模块依赖加载)
from astrbot.core.provider.register import llm_tools
from mcagent.link.server import LinkRemoteError
from mcagent.places import format_places_for_llm, merge_places
from mcagent.skills import CharacterSkills


def _make_cfg(*, places=()):
    return SimpleNamespace(
        player_client=SimpleNamespace(places=list(places)),
        link=SimpleNamespace(request_timeout_seconds=3.0),
    )


class FakeStatusClient:
    def __init__(self, username="Mono_official"):
        self.username = username

    async def status(self):
        return {
            "state": "connected",
            "connected": True,
            "username": self.username,
            "self": {"x": 10.0, "y": 64.0, "z": 20.0},
        }


class FakeLink:
    def __init__(self, *, connected=True, places=None, fail_with=None):
        self.connected = connected
        self.places = list(places or [])
        self.fail_with = fail_with
        self.calls = []

    def is_connected(self):
        return self.connected

    async def request(self, method, params=None, timeout=5.0):
        params = dict(params or {})
        self.calls.append((method, params))
        if self.fail_with is not None:
            raise self.fail_with
        if method == "place.list":
            return {"places": list(self.places), "count": len(self.places)}
        if method == "place.set":
            place = {
                "name": params["name"],
                "x": params.get("x", 1.0),
                "y": params.get("y", 64.0),
                "z": params.get("z", 1.0),
                "dimension": params.get("dimension", "minecraft:overworld"),
                "range": params.get("range", 2),
                "stay_seconds": params.get("stay_seconds", 10.0),
                "source": params.get("source", "llm"),
            }
            existing = next((p for p in self.places if p.get("name") == params["name"]), None)
            mode = params.get("mode", "upsert")
            if mode == "add" and existing is not None:
                raise LinkRemoteError(-32004, f"地点「{params['name']}」已存在（修改请用更新）", {"reason": "place_exists"})
            if mode == "update" and existing is None:
                raise LinkRemoteError(-32004, f"未找到地点「{params['name']}」", {"reason": "place_not_found"})
            action = "updated" if existing is not None else "added"
            if existing is not None:
                existing.update(place)
            else:
                self.places.append(place)
            return {"ok": True, "action": action, "place": place}
        if method == "place.remove":
            existing = next((p for p in self.places if p.get("name") == params["name"]), None)
            if existing is None:
                raise LinkRemoteError(-32004, f"未找到地点「{params['name']}」", {"reason": "place_not_found"})
            self.places.remove(existing)
            return {"ok": True, "removed": True, "place": existing}
        raise AssertionError(f"unexpected method {method}")


def _skills(link=None, places=(), audit=None):
    return CharacterSkills(
        FakeStatusClient(), None, config=_make_cfg(places=places), audit=audit, link=link
    )


# ------------------------------------------------------------------ places helpers
def test_merge_places_dynamic_overrides_static_and_formats():
    merged = merge_places(
        [{"name": "家", "x": 1, "y": 64, "z": 2, "source": "mc_command", "range": 3}],
        [
            {"name": "家", "x": 9, "y": 9, "z": 9},
            {"name": "松林站", "x": 3, "y": 64, "z": 4},
        ],
    )
    assert [p["name"] for p in merged] == ["家", "松林站"]
    assert merged[0]["source"] == "mc_command"
    assert merged[1]["static"] is True and merged[1]["source"] == "config"
    text = format_places_for_llm(merged)
    assert "家：(1, 64, 2)" in text and "松林站" in text and "插件配置（只读）" in text
    assert "暂无已登记地点" in format_places_for_llm([])
    merged2 = merge_places(None, [{"name": "甲", "x": 1, "y": 2, "z": 3}])
    assert len(merged2) == 1


# ------------------------------------------------------------------ skills layer
def test_place_add_without_coords_uses_online_character_and_defaults():
    link = FakeLink()
    skills = _skills(link)
    out = asyncio.run(skills.place_set(action="add", name="家", actor="Alice"))
    assert "已登记地点" in out and "家" in out
    method, params = link.calls[-1]
    assert method == "place.set"
    assert params["mode"] == "add"
    assert params["player"] == "Mono_official"
    assert params["source"] == "llm"


def test_place_add_with_coords_and_options():
    link = FakeLink()
    skills = _skills(link)
    out = asyncio.run(
        skills.place_set(action="add", name="小黑塔", x=10.5, y=70, z=-3, range_value=4, stay_seconds=20.0)
    )
    assert "已登记地点" in out
    _, params = link.calls[-1]
    assert (params["x"], params["y"], params["z"]) == (10.5, 70, -3)
    assert params["range"] == 4 and params["stay_seconds"] == 20.0
    assert "player" not in params


def test_member_cannot_update_or_remove_owner_place_but_can_edit_llm_place():
    owner_place = {"name": "家", "x": 1, "y": 64, "z": 2, "source": "mc_command"}
    link = FakeLink(places=[owner_place])
    skills = _skills(link)
    denied = asyncio.run(skills.place_set(action="update", name="家", x=5, y=64, z=5, privileged=False))
    assert "拒绝" in denied and "只有管理员" in denied
    assert all(method != "place.set" for method, _ in link.calls)

    link2 = FakeLink(places=[{"name": "树林", "x": 1, "y": 64, "z": 2, "source": "llm"}])
    skills2 = _skills(link2)
    ok = asyncio.run(skills2.place_set(action="update", name="树林", x=5, y=64, z=5, privileged=False))
    assert "已更新地点" in ok
    assert link2.calls[-1][1]["mode"] == "update"

    link3 = FakeLink(places=[owner_place])
    skills3 = _skills(link3)
    denied_rm = asyncio.run(skills3.place_remove(name="家", privileged=False))
    assert "拒绝" in denied_rm
    assert all(method != "place.remove" for method, _ in link3.calls)


def test_admin_update_of_static_config_place_creates_dynamic_override():
    link = FakeLink(places=[])
    skills = _skills(link, places=[{"name": "松林站", "x": 3, "y": 64, "z": 4}])
    out = asyncio.run(
        skills.place_set(action="update", name="松林站", x=8, y=65, z=9, privileged=True)
    )
    assert "已登记地点" in out or "已更新地点" in out
    methods = [(m, p.get("mode")) for m, p in link.calls]
    assert methods == [("place.set", "update"), ("place.set", "upsert")]
    assert link.places[0]["x"] == 8


def test_admin_removes_dynamic_place_and_static_place_is_explained():
    link = FakeLink(places=[{"name": "家", "x": 1, "y": 64, "z": 2, "source": "mc_command"}])
    skills = _skills(link, places=[{"name": "松林站", "x": 3, "y": 64, "z": 4}])
    removed = asyncio.run(skills.place_remove(name="家", privileged=True))
    assert "已删除地点" in removed and link.places == []
    static_rm = asyncio.run(skills.place_remove(name="松林站", privileged=True))
    assert "插件配置" in static_rm and "player_client.places" in static_rm


def test_places_text_merges_dynamic_and_static_and_notes_disconnected():
    link = FakeLink(places=[{"name": "家", "x": 1, "y": 64, "z": 2, "source": "llm"}])
    skills = _skills(link, places=[{"name": "松林站", "x": 3, "y": 64, "z": 4}])
    text = asyncio.run(skills.places_text())
    assert "家" in text and "松林站" in text and "链路未连接" not in text

    off = _skills(FakeLink(connected=False), places=[{"name": "松林站", "x": 3, "y": 64, "z": 4}])
    text_off = asyncio.run(off.places_text())
    assert "松林站" in text_off and "服务端链路未连接" in text_off
    res = asyncio.run(off.place_set(action="add", name="家", x=1, y=64, z=2))
    assert "服务端链路未连接" in res


def test_commission_uses_dynamic_place():
    link = FakeLink(places=[{"name": "新家", "x": 12, "y": 64, "z": 30, "source": "mc_command", "range": 2}])

    class MoveClient:
        def __init__(self):
            self.moves = []

        async def status(self):
            return {"state": "connected", "connected": True, "username": "Mono_official",
                    "self": {"x": 0.0, "y": 64.0, "z": 0.0}}

        async def move(self, x, y, z, **kwargs):
            self.moves.append((x, y, z, kwargs))
            return {"result": "arrived"}

        async def chat(self, text, request_id=None):
            return {"ok": True}

    class NoopTasks:
        def get(self, _tid):
            return None

        def submit(self, **_kwargs):
            return SimpleNamespace(ok=False, message="stub")

    cfg = SimpleNamespace(
        player_client=SimpleNamespace(
            places=[], regions=[], nav_timeout_seconds=5.0, max_move_distance=256.0,
        ),
        link=SimpleNamespace(request_timeout_seconds=3.0),
    )
    skills = CharacterSkills(MoveClient(), NoopTasks(), config=cfg, link=link, sleep=lambda _s: asyncio.sleep(0))
    res = asyncio.run(skills.commission_to_place("新家", requester="alice"))
    # 任务管理器是桩：走到 submit 即说明地点已从动态登记解析成功
    assert res["ok"] is False and res["message"] == "拒绝：stub"
    assert any(method == "place.list" for method, _ in link.calls)
    # 动态列表里没有的地点仍按未登记拒绝
    missing = asyncio.run(skills.commission_to_place("不存在", requester="alice"))
    assert "未登记地点" in missing["message"]


# ------------------------------------------------------------------ main.py tool
class ToolFakeSkills:
    def __init__(self):
        self.calls = []

    async def places_text(self):
        self.calls.append(("list",))
        return "已登记地点：\n- 家：(1, 64, 2)"

    async def place_set(self, **kwargs):
        self.calls.append(("set", kwargs))
        return f"已登记地点：{kwargs['name']}"

    async def place_remove(self, **kwargs):
        self.calls.append(("remove", kwargs))
        return f"已删除地点「{kwargs['name']}」"


class ToolFakeLink:
    def __init__(self):
        self.calls = []
        self.session = None

    def is_connected(self):
        return True

    async def request(self, method, params=None, timeout=5.0):
        self.calls.append((method, params))
        return {}


def _plugin(actor_role="member", skills=None, tools_enabled=True, mc_names=("Mono",)):
    main = _load_plugin_main()
    plugin = object.__new__(main.MCAgentPlugin)
    plugin.cfg = SimpleNamespace(
        owner_name="",
        features=SimpleNamespace(tools=tools_enabled, approval=True),
        link=SimpleNamespace(request_timeout_seconds=5.0),
    )
    plugin.router = SimpleNamespace(is_llm=lambda _a: True)
    plugin.identity = SimpleNamespace()
    plugin.skills = skills or ToolFakeSkills()
    plugin.audit = None
    plugin.approval_flow = None
    plugin.conversation = None
    plugin.state = None
    plugin.link = ToolFakeLink()
    plugin._last_stop_task = None
    actor = SimpleNamespace(
        user_id="u-alice", role=actor_role, mc_names=list(mc_names),
        name="Owner" if actor_role == "admin" else "Alice",
    )
    plugin._resolve_actor = lambda _event: actor
    return plugin


def _call(plugin, **kwargs):
    return asyncio.run(plugin.mc_place(FakeEvent(), **kwargs))


def test_mc_place_tool_registered_with_expected_schema():
    _load_plugin_main()
    assert llm_tools.get_func("mc_place") is not None
    props = llm_tools.get_func("mc_place").parameters["properties"]
    assert set(props) == {"action", "name", "x", "y", "z", "player", "range", "stay_seconds"}
    assert props["action"]["type"] == "string"
    assert props["x"]["type"] == "number"


def test_mc_place_list_and_add_dispatch():
    skills = ToolFakeSkills()
    plugin = _plugin(skills=skills)
    assert "家" in _call(plugin, action="list")
    out = _call(plugin, action="add", name="矿洞", x=1, y=2, z=3)
    assert "已登记地点" in out
    kind, kwargs = skills.calls[-1]
    assert kind == "set"
    assert kwargs["action"] == "add" and kwargs["privileged"] is False
    assert (kwargs["x"], kwargs["y"], kwargs["z"]) == (1.0, 2.0, 3.0)
    assert kwargs["source"] == "llm"


def test_mc_place_add_without_coords_and_partial_coords():
    skills = ToolFakeSkills()
    plugin = _plugin(skills=skills)
    out = _call(plugin, action="添加", name="营地")
    assert "已登记地点" in out
    _, kwargs = skills.calls[-1]
    assert kwargs["x"] is None and kwargs["player"] == ""

    bad = _call(plugin, action="add", name="营地", x=1, y=2)
    assert "必须同时提供 x、y、z" in bad
    bad_range = _call(plugin, action="add", name="营地", range=65)
    assert "1–64" in bad_range
    bad_stay = _call(plugin, action="add", name="营地", stay_seconds=3601)
    assert "0–3600" in bad_stay
    bad_num = _call(plugin, action="add", name="营地", x="abc", y=1, z=2)
    assert "必须是数字" in bad_num


def test_mc_place_member_cannot_use_other_player_position_but_admin_can():
    skills = ToolFakeSkills()
    member = _plugin(skills=skills, actor_role="member", mc_names=("Alex",))
    denied = _call(member, action="add", name="别处", player="Steve")
    assert "拒绝" in denied and "普通成员" in denied
    allowed = _call(member, action="add", name="别处", player="Alex")
    assert "已登记地点" in allowed

    admin = _plugin(skills=skills, actor_role="admin", mc_names=())
    ok = _call(admin, action="add", name="别处", player="Steve")
    assert "已登记地点" in ok
    _, kwargs = skills.calls[-1]
    assert kwargs["privileged"] is True and kwargs["player"] == "Steve"


def test_mc_place_remove_and_unknown_action():
    skills = ToolFakeSkills()
    plugin = _plugin(skills=skills)
    assert "已删除地点" in _call(plugin, action="remove", name="家")
    kind, kwargs = skills.calls[-1]
    assert kind == "remove" and kwargs["name"] == "家" and kwargs["privileged"] is False
    assert "未知 action" in _call(plugin, action="explode")
    assert "缺少必需参数" in _call(plugin, action="add")
