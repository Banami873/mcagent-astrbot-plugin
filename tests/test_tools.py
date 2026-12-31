"""Focused tests for the Stage-2 tool surface (3 core LLM tools).

Loads the real plugin class from ``main.py`` through the synthetic-package
loader in ``test_wake_flow`` so the ``@filter.llm_tool`` registrations are
exercised without a running AstrBot instance.  Only tool dispatch, argument
validation and per-request tool filtering are covered; the underlying
``CharacterSkills`` behaviour stays covered by ``test_skills.py``.
"""

import asyncio
import json
from types import SimpleNamespace

from test_wake_flow import FakeEvent, _load_plugin_main

from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.provider.register import llm_tools

CORE_TOOLS = (
    "mc_status",
    "mc_place",
    "mc_actions",
    "mc_do",
    "mc_observe",
    "mc_task",
    "mc_command_exec",
)


def _actor(role="member", mc_names=("Mono",)):
    return SimpleNamespace(user_id="u-alice", role=role, mc_names=list(mc_names), name="Alice" if role == "member" else "Owner")


class FakeLink:
    def __init__(self, connected=True):
        self.connected = connected
        self.calls = []
        self.session = None

    def is_connected(self):
        return self.connected

    async def request(self, method, params=None, timeout=5.0):
        self.calls.append((method, dict(params or {}), timeout))
        if method == "status.get":
            return {
                "server_name": "测试服",
                "node_id": "srv-1",
                "mc_version": "1.21.1",
                "mod_version": "0.1.0",
                "players_online": 2,
                "max_players": 10,
                "tps": 20.0,
                "uptime_seconds": 3600,
                "bots": ["Mono"],
            }
        if method == "players.list":
            return {
                "players": [
                    {"name": "Mono", "is_bot": True},
                    {"name": "Alex", "is_bot": False},
                ]
            }
        if method == "player.get":
            name = (params or {}).get("player", "")
            return {
                "name": name,
                "is_bot": name == "Mono",
                "health": 20,
                "position": {"x": 1.0, "y": 64.0, "z": 2.0},
            }
        raise AssertionError(f"unexpected method {method}")


class FakeSkills:
    def __init__(self):
        self.calls = []
        self.status_text = "角色状态：在线（坐标 1, 64, 2）"
        self.commission_result = {
            "message": "已去往松林站并停留",
            "notify_qq": False,
            "duplicate": False,
            "qq_text": "",
        }
        self.online_result = {
            "ok": True,
            "already_online": False,
            "state": "connected",
            "message": "已重新上线并连接成功",
        }

    async def status(self):
        self.calls.append(("status",))
        return self.status_text

    async def inventory(self):
        self.calls.append(("inventory",))
        return "背包：面包 ×3"

    async def sort_inventory(self):
        self.calls.append(("sort_inventory",))
        return "背包已整理"

    async def say(self, text):
        self.calls.append(("say", text))
        return f"已说：{text}"

    async def go(self, x, y, z, *, requester="", range_radius=1, sneak=False):
        self.calls.append(("go", x, y, z, requester, range_radius, sneak))
        return f"已到达 {x},{y},{z}"

    async def turn(self, x, y, z):
        self.calls.append(("turn", x, y, z))
        return "已转向"

    async def swim(self, x, y, z, timeout_ms=None):
        self.calls.append(("swim", x, y, z, timeout_ms))
        return "已游到对岸"

    async def shield(self, hold_ms=1200):
        self.calls.append(("shield", hold_ms))
        return "已举盾格挡后放下"

    async def commission_to_place(self, place, *, requester=""):
        self.calls.append(("commission", place, requester))
        return dict(self.commission_result)

    async def equip(self, item, destination="hand"):
        self.calls.append(("equip", item, destination))
        return "已装备"

    async def toss(self, item, count=1):
        self.calls.append(("toss", item, count))
        return "已丢弃"

    async def eat(self, item=None):
        self.calls.append(("eat", item))
        return "已吃"

    async def interact(self, x, y, z):
        self.calls.append(("interact", x, y, z))
        return "已操作"

    async def follow(self, player, *, requester=""):
        self.calls.append(("follow", player, requester))
        return "已跟随"

    async def flee(self):
        self.calls.append(("flee",))
        return "已远离危险"

    def stop(self, task_id=None):
        self.calls.append(("stop",) if task_id is None else ("stop", task_id))
        return "已叫停"

    async def go_offline(self, reason="", *, requester=""):
        self.calls.append(("go_offline", reason, requester))
        return "已主动下线休息"

    async def come_online(self, *, requester=""):
        self.calls.append(("come_online", requester))
        return dict(self.online_result)

    async def task_catalog(self):
        self.calls.append(("task_catalog",))
        return "任务目录：woodcut.gather"

    async def submit_task(self, task, params=None, *, task_id=None, requester="", origin_kind="", origin_ref=""):
        self.calls.append(("task_submit", task, params, task_id, requester))
        return f"已提交任务 {task}"

    async def task_status(self, task_id=None):
        self.calls.append(("task_status", task_id))
        return "任务状态：running"

    async def task_append(self, text, task_id=None, *, replan=True):
        self.calls.append(("task_append", text, task_id))
        return f"已追加要求：{text}"

    async def task_plan(self, plan, task_id=None, **kwargs):
        self.calls.append(("task_plan", plan, task_id, kwargs.get("description", "")))
        return f"计划已更新：{len(plan)} 步"

    async def actions_catalog(self, category="all"):
        self.calls.append(("actions_catalog", category))
        return f"动作目录（{category}）"

    async def run_do(self, action, params=None, *, requester="", origin_kind="", origin_ref=""):
        self.calls.append(("run_do", action, params, requester))
        return f"已执行动作 {action}"

    async def observe(self, radius=6, block=None):
        self.calls.append(("observe", radius, block))
        return "观察结果：在线"


def _plugin(
    *,
    actor=None,
    skills=None,
    tools_enabled=True,
    connected=True,
    approval=True,
    approval_flow=None,
    audit=None,
):
    main = _load_plugin_main()
    plugin = object.__new__(main.MCAgentPlugin)
    plugin.cfg = SimpleNamespace(
        features=SimpleNamespace(tools=tools_enabled, approval=approval),
        link=SimpleNamespace(request_timeout_seconds=2.0),
        owner_name="Owner",
        approval=SimpleNamespace(ttl_seconds=60),
        admins=[],
    )
    plugin.router = SimpleNamespace(is_llm=lambda _adapter_id: True)
    plugin.identity = SimpleNamespace(
        select_for_names=lambda names: SimpleNamespace(
            kind="online", mc_name=(list(names)[0] if names else "")
        )
    )
    plugin.link = FakeLink(connected=connected)
    plugin.skills = skills
    plugin.audit = audit
    plugin.approval_flow = approval_flow
    plugin.conversation = None
    plugin.state = None
    plugin._last_stop_task = None
    plugin._resolve_actor = lambda _event: actor or _actor()
    return plugin


def _toolset(*names):
    toolset = ToolSet()
    for name in names:
        toolset.add_tool(
            FunctionTool(
                name=name,
                parameters={"type": "object", "properties": {}},
                description="",
                handler=None,
            )
        )
    return toolset


def test_core_tools_are_registered_with_compact_schemas():
    main = _load_plugin_main()
    for name in CORE_TOOLS:
        assert hasattr(main.MCAgentPlugin, name)
    leftovers = [
        name
        for name in dir(main.MCAgentPlugin)
        if name.startswith(("mc_character_", "mc_players_", "mc_player_"))
    ]
    assert leftovers == [], f"旧工具仍留在插件类上：{leftovers}"

    registered = {f.name for f in llm_tools.func_list}
    assert set(CORE_TOOLS) <= registered
    stale = {
        "mc_players_list",
        "mc_player_get",
        "mc_character_status",
        "mc_character_offline",
        "mc_character_say",
        "mc_character_go",
        "mc_character_turn",
        "mc_character_swim",
        "mc_character_shield",
        "mc_character_commission_to_place",
        "mc_character_inventory",
        "mc_character_sort_inventory",
        "mc_character_equip",
        "mc_character_toss",
        "mc_character_eat",
        "mc_character_interact",
        "mc_character_follow",
        "mc_character_flee",
        "mc_character_stop",
    }
    assert not (stale & registered), f"旧工具仍在注册表：{sorted(stale & registered)}"

    status_props = llm_tools.get_func("mc_status").parameters["properties"]
    assert set(status_props) == {"what", "player"}
    assert status_props["what"]["type"] == "string"

    assert "mc_character" not in registered

    command_props = llm_tools.get_func("mc_command_exec").parameters["properties"]
    assert set(command_props) == {"command"}

    place_props = llm_tools.get_func("mc_place").parameters["properties"]
    assert set(place_props) == {"action", "name", "x", "y", "z", "player", "range", "stay_seconds"}

    actions_props = llm_tools.get_func("mc_actions").parameters["properties"]
    assert set(actions_props) == {"category"}
    assert actions_props["category"]["type"] == "string"

    do_props = llm_tools.get_func("mc_do").parameters["properties"]
    assert set(do_props) == {"action", "params"}
    assert do_props["action"]["type"] == "string"
    assert do_props["params"]["type"] == "object"

    observe_props = llm_tools.get_func("mc_observe").parameters["properties"]
    assert set(observe_props) == {"radius", "block"}
    assert observe_props["radius"]["type"] == "number"
    assert observe_props["block"]["type"] == "string"

    task_props = llm_tools.get_func("mc_task").parameters["properties"]
    assert set(task_props) == {"action", "task_id", "text", "plan", "template", "params", "replan"}
    assert task_props["action"]["type"] == "string"
    assert task_props["task_id"]["type"] == "string"
    assert task_props["text"]["type"] == "string"


def test_mc_status_overview_and_single_queries():
    skills = FakeSkills()
    plugin = _plugin(skills=skills)
    event = FakeEvent()

    overview = asyncio.run(plugin.mc_status(event))
    assert "【服务器】" in overview and "测试服" in overview
    assert "【在线玩家】" in overview and "Mono" in overview and "Alex" in overview
    assert "位置=(1.00, 64.00, 2.00)" in overview
    assert "【你的角色】" in overview and skills.status_text in overview
    assert [c[0] for c in plugin.link.calls] == ["status.get", "players.list", "player.get", "player.get"]
    assert skills.calls == [("status",)]

    plugin.link.calls.clear()
    server = asyncio.run(plugin.mc_status(event, what="server"))
    assert "测试服" in server and "在线玩家" not in server
    assert [c[0] for c in plugin.link.calls] == ["status.get"]

    plugin.link.calls.clear()
    players = asyncio.run(plugin.mc_status(event, what="在线玩家"))
    assert "Mono" in players and "服务器：" not in players
    assert "位置=(1.00, 64.00, 2.00)" in players
    assert [c[0] for c in plugin.link.calls] == ["players.list", "player.get", "player.get"]

    plugin.link.calls.clear()
    mine = asyncio.run(plugin.mc_status(event, what="player"))
    assert "Mono" in mine
    assert plugin.link.calls[-1][:2] == ("player.get", {"player": "Mono"})

    plugin.link.calls.clear()
    character = asyncio.run(plugin.mc_status(event, what="character"))
    assert character == skills.status_text
    assert plugin.link.calls == []


def test_mc_status_player_query_respects_member_scope_and_admin_override():
    plugin = _plugin(actor=_actor(role="member", mc_names=("Mono",)))
    event = FakeEvent()
    denied = asyncio.run(plugin.mc_status(event, what="player", player="Alex"))
    assert "普通成员只能查询自己绑定的玩家信息" in denied
    assert plugin.link.calls == []

    plugin = _plugin(actor=_actor(role="admin", mc_names=("OwnerBot",)))
    allowed = asyncio.run(plugin.mc_status(event, what="player", player="Alex"))
    assert '"name": "Alex"' in allowed
    assert plugin.link.calls[-1][:2] == ("player.get", {"player": "Alex"})


def test_mc_status_rejects_unknown_query_and_handles_disconnected_server():
    plugin = _plugin(skills=FakeSkills())
    event = FakeEvent()
    unknown = asyncio.run(plugin.mc_status(event, what="map"))
    assert "未知查询类型" in unknown
    assert plugin.link.calls == []

    plugin = _plugin(skills=FakeSkills(), connected=False)
    overview = asyncio.run(plugin.mc_status(event))
    assert "服务器未连接" in overview
    assert "在线名单未知" in overview
    assert "角色状态：在线" in overview
    assert plugin.link.calls == []


def test_mc_status_requires_enabled_llm_tools():
    plugin = _plugin(skills=None, tools_enabled=False)
    assert asyncio.run(plugin.mc_status(FakeEvent())) == "MC Agent 工具已关闭"

    plugin = _plugin(skills=None)
    plugin.router = SimpleNamespace(is_llm=lambda _adapter_id: False)
    assert "不属于 LLM 适配器" in asyncio.run(plugin.mc_status(FakeEvent()))


def test_mc_character_requires_action_and_online_runs_program():
    skills = FakeSkills()
    plugin = _plugin(skills=skills)
    event = FakeEvent()
    missing = asyncio.run(plugin.mc_character(event))
    assert "缺少 action" in missing

    unknown = asyncio.run(plugin.mc_character(event, action="fly"))
    assert "未知 action" in unknown

    for action in ("online", "login", "wake"):
        result = asyncio.run(plugin.mc_character(event, action=action))
        assert "已重新上线并连接成功" in result, action
        assert skills.calls[-1] == ("come_online", "u-alice")

    rejected = asyncio.run(plugin.mc_character(event, action="online", args={"wait": 3}))
    assert "未知参数 wait" in rejected

    skills.online_result = {
        "ok": False, "already_online": False, "state": "disconnected",
        "message": "角色当前为意外断线，不是主动下线状态，未重复叫醒上线",
    }
    failed = asyncio.run(plugin.mc_character(event, action="online"))
    assert "不是主动下线状态" in failed


def test_mc_character_validates_action_arguments():
    skills = FakeSkills()
    plugin = _plugin(skills=skills)
    event = FakeEvent()

    assert "不是合法 JSON 对象" in asyncio.run(
        plugin.mc_character(event, action="say", args="{bad json")
    )
    assert "必须是 JSON 对象" in asyncio.run(
        plugin.mc_character(event, action="say", args=["hi"])
    )
    assert "未知参数" in asyncio.run(
        plugin.mc_character(event, action="say", args={"text": "hi", "extra": 1})
    )
    assert "缺少必需参数 text" in asyncio.run(
        plugin.mc_character(event, action="say", args={})
    )
    assert "参数 x 必须是数字" in asyncio.run(
        plugin.mc_character(event, action="go", args={"x": "far", "y": 64, "z": 0})
    )
    assert "必须是有限数字" in asyncio.run(
        plugin.mc_character(event, action="turn", args={"x": "nan", "y": 64, "z": 0})
    )
    assert "未知参数" in asyncio.run(
        plugin.mc_character(event, action="status", args={"x": 1})
    )
    assert "参数 count 不能小于 1" in asyncio.run(
        plugin.mc_character(event, action="toss", args={"item": "bread", "count": 0})
    )
    assert "参数 sneak 必须是布尔值" in asyncio.run(
        plugin.mc_character(
            event, action="go", args={"x": 1, "y": 64, "z": 2, "sneak": "maybe"}
        )
    )
    assert skills.calls == [], "校验失败不得调用角色技能"


def test_mc_character_dispatches_actions_and_accepts_json_string_args():
    skills = FakeSkills()
    plugin = _plugin(skills=skills)
    event = FakeEvent()

    assert asyncio.run(plugin.mc_character(event, action="status")) == skills.status_text
    assert asyncio.run(plugin.mc_character(event, action="inventory")) == "背包：面包 ×3"
    assert asyncio.run(plugin.mc_character(event, action="sort")) == "背包已整理"
    assert asyncio.run(plugin.mc_character(event, action="flee")) == "已远离危险"

    spoken = asyncio.run(
        plugin.mc_character(event, action="say", args=json.dumps({"text": "你好"}))
    )
    assert spoken == "已说：你好"

    moved = asyncio.run(
        plugin.mc_character(
            event,
            action="go",
            args={"x": 10, "y": 64, "z": -3, "range_radius": 2, "sneak": True},
        )
    )
    assert moved.startswith("已到达 10.0,64.0,-3.0")
    assert skills.calls[-1] == ("go", 10.0, 64.0, -3.0, "u-alice", 2, True)

    asyncio.run(
        plugin.mc_character(event, action="turn", args={"x": 0, "y": 70, "z": 0})
    )
    assert skills.calls[-1] == ("turn", 0.0, 70.0, 0.0)

    asyncio.run(
        plugin.mc_character(
            event, action="swim", args={"x": 5, "y": 62, "z": 5, "timeout_ms": 0}
        )
    )
    assert skills.calls[-1] == ("swim", 5.0, 62.0, 5.0, None)

    asyncio.run(
        plugin.mc_character(event, action="shield", args={"hold_ms": 1500})
    )
    assert skills.calls[-1] == ("shield", 1500)

    asyncio.run(
        plugin.mc_character(
            event, action="equip", args={"item": "iron_sword", "destination": "hand"}
        )
    )
    assert skills.calls[-1] == ("equip", "iron_sword", "hand")

    asyncio.run(
        plugin.mc_character(event, action="toss", args={"item": "dirt", "count": 3})
    )
    assert skills.calls[-1] == ("toss", "dirt", 3)

    asyncio.run(plugin.mc_character(event, action="eat"))
    assert skills.calls[-1] == ("eat", None)

    asyncio.run(
        plugin.mc_character(event, action="interact", args={"x": 1, "y": 2, "z": 3})
    )
    assert skills.calls[-1] == ("interact", 1.0, 2.0, 3.0)

    asyncio.run(
        plugin.mc_character(event, action="follow", args={"player": "Alex"})
    )
    assert skills.calls[-1] == ("follow", "Alex", "u-alice")

    assert asyncio.run(plugin.mc_character(event, action="stop")) == "已叫停"
    assert skills.calls[-1] == ("stop",)

    offline = asyncio.run(
        plugin.mc_character(event, action="offline", args={"reason": "困了"})
    )
    assert "已主动下线休息" in offline
    assert skills.calls[-1] == ("go_offline", "困了", "u-alice")


def test_mc_character_commission_notifies_and_audits():
    rows = []
    skills = FakeSkills()
    plugin = _plugin(skills=skills, audit=SimpleNamespace(write=rows.append))
    event = FakeEvent()

    out = asyncio.run(
        plugin.mc_character(event, action="commission_to_place", args={"place": "松林站"})
    )
    assert out == "已去往松林站并停留"
    assert skills.calls[-1] == ("commission", "松林站", "u-alice")
    assert rows == [
        {"kind": "character.commission.tool", "place": "松林站", "notify_qq": False}
    ]


def test_mc_character_unavailable_when_skills_disabled():
    plugin = _plugin(skills=None)
    assert asyncio.run(plugin.mc_character(FakeEvent(), action="status")) == "角色控制未启用"


def test_mc_command_exec_is_admin_only_and_strips_leading_slash():
    member = _plugin(actor=_actor(role="member"), skills=None)
    assert asyncio.run(member.mc_command_exec(FakeEvent(), command="weather clear")) == "拒绝：只有管理员可以执行该操作"

    calls = []

    class FakeApprovalFlow:
        async def request(self, actor, command, **kwargs):
            calls.append((actor.name, command, kwargs))
            return SimpleNamespace(action="deny", reason="不在白名单", delivery_failed=False)

    admin = _plugin(
        actor=_actor(role="admin"),
        skills=None,
        approval_flow=FakeApprovalFlow(),
    )
    event = FakeEvent()
    assert asyncio.run(admin.mc_command_exec(event, command="  ")) == "拒绝：命令为空"
    denied = asyncio.run(admin.mc_command_exec(event, command="/weather clear"))
    assert denied == "拒绝：不在白名单"
    assert calls == [
        (
            "Owner",
            "weather clear",
            {"server_id": "", "origin_umo": event.unified_msg_origin, "origin": "llm_tool"},
        )
    ]


def test_on_llm_request_hides_unavailable_tools_per_request():
    event = FakeEvent()
    event.extras["mcagent_wake"] = {"ok": True, "already_online": False, "state": "connected"}
    skills = FakeSkills()

    def run(actor, *, skills_obj, tools_enabled=True):
        plugin = _plugin(actor=actor, skills=skills_obj, tools_enabled=tools_enabled)
        req = SimpleNamespace(
            system_prompt="BASE",
            func_tool=_toolset(
                "mc_status", "mc_place", "mc_actions", "mc_do",
                "mc_observe", "mc_task", "mc_command_exec", "other_tool",
            ),
        )
        asyncio.run(plugin.on_llm_request(event, req))
        names = {t.name for t in req.func_tool.tools}
        return names, req.system_prompt

    names, prompt = run(_actor(role="admin"), skills_obj=skills)
    assert names == {
        "mc_status", "mc_place", "mc_actions", "mc_do", "mc_observe",
        "mc_task", "mc_command_exec", "other_tool",
    }
    assert prompt.startswith("BASE")
    assert "角色控制已启用" in prompt
    assert "离线叫醒" in prompt

    names, prompt = run(_actor(role="member"), skills_obj=skills)
    assert names == {
        "mc_status", "mc_place", "mc_actions", "mc_do", "mc_observe",
        "mc_task", "other_tool",
    }
    assert "只有管理员" not in prompt
    assert "角色控制已启用" in prompt

    names, prompt = run(_actor(role="member"), skills_obj=None)
    assert names == {"mc_status", "other_tool"}
    assert "角色控制已启用" not in prompt

    names, prompt = run(_actor(role="admin"), skills_obj=skills, tools_enabled=False)
    assert names == {"other_tool"}
    assert "角色控制已启用" not in prompt


def test_mc_character_task_actions_validate_and_dispatch():
    skills = FakeSkills()
    plugin = _plugin(skills=skills)
    event = FakeEvent()

    assert asyncio.run(plugin.mc_character(event, action="task_catalog")) == "任务目录：woodcut.gather"
    assert skills.calls[-1] == ("task_catalog",)
    assert asyncio.run(plugin.mc_character(event, action="tasks")) == "任务目录：woodcut.gather"

    submitted = asyncio.run(
        plugin.mc_character(
            event,
            action="task_submit",
            args={"task": "woodcut.gather", "params": {"region": "home_yard"}, "task_id": "t1"},
        )
    )
    assert "已提交任务 woodcut.gather" in submitted
    assert skills.calls[-1] == ("task_submit", "woodcut.gather", {"region": "home_yard"}, "t1", "u-alice")

    bad_params = asyncio.run(
        plugin.mc_character(event, action="task_submit", args={"task": "woodcut.gather", "params": []})
    )
    assert "必须是 JSON 对象" in bad_params
    missing = asyncio.run(plugin.mc_character(event, action="task_submit", args={}))
    assert "缺少必需参数 task" in missing
    extra = asyncio.run(
        plugin.mc_character(event, action="task_submit", args={"task": "woodcut.gather", "coords": [[1, 2, 3]]})
    )
    assert "未知参数 coords" in extra
    no_call = len(skills.calls)

    assert asyncio.run(plugin.mc_character(event, action="task_status")) == "任务状态：running"
    assert skills.calls[-1] == ("task_status", None)
    assert asyncio.run(plugin.mc_character(event, action="task_status", args={"task_id": "t1"})) == "任务状态：running"
    assert skills.calls[-1] == ("task_status", "t1")
    assert "未知参数" in asyncio.run(
        plugin.mc_character(event, action="task_status", args={"task_id": "t1", "x": 1})
    )

    assert asyncio.run(plugin.mc_character(event, action="task_cancel", args={"task_id": "t1"})) == "已叫停"
    assert skills.calls[-1] == ("stop", "t1")
    assert len(skills.calls) == no_call + 3


def test_stop_hook_prefers_task_cancel_route_and_falls_back_to_stop():
    main = _load_plugin_main()
    plugin = _plugin(skills=FakeSkills())
    calls = []

    class Client:
        async def task_cancel(self, run_id, reason="cancelled"):
            calls.append(("task_cancel", run_id, reason))
            return {"ok": True}

        async def stop(self, request_id=None):
            calls.append(("stop", request_id))
            return {"stopped": True}

    plugin.player_client = Client()
    plugin.tasks = SimpleNamespace(get=lambda tid: {"task_id": tid, "run_id": "r1" if tid == "t1" else ""})
    plugin._tasks = set()

    async def run_hook(tid):
        plugin._stop_character(tid)
        await plugin._last_stop_task

    asyncio.run(run_hook("t1"))
    assert calls == [("task_cancel", "r1", "cancelled")]

    calls.clear()
    asyncio.run(run_hook("legacy"))
    assert calls == [("stop", "legacy")]

    calls.clear()

    async def boom(run_id, reason="cancelled"):
        calls.append(("task_cancel", run_id, reason))
        raise RuntimeError("gone")

    plugin.player_client.task_cancel = boom
    asyncio.run(run_hook("t1"))
    assert calls == [("task_cancel", "r1", "cancelled"), ("stop", "t1")]


def test_mc_actions_category_dispatch_and_validation():
    skills = FakeSkills()
    plugin = _plugin(skills=skills)
    event = FakeEvent()

    assert asyncio.run(plugin.mc_actions(event)) == "动作目录（all）"
    assert skills.calls[-1] == ("actions_catalog", "all")
    assert asyncio.run(plugin.mc_actions(event, category="动作")) == "动作目录（actions）"
    assert skills.calls[-1] == ("actions_catalog", "actions")
    assert asyncio.run(plugin.mc_actions(event, category="TASKS")) == "动作目录（tasks）"
    assert skills.calls[-1] == ("actions_catalog", "tasks")
    assert "未知 category" in asyncio.run(plugin.mc_actions(event, category="map"))
    assert skills.calls[-1] == ("actions_catalog", "tasks")


def test_mc_do_validates_and_dispatches():
    skills = FakeSkills()
    plugin = _plugin(skills=skills)
    event = FakeEvent()

    missing = asyncio.run(plugin.mc_do(event))
    assert "缺少必需参数 action" in missing
    assert "params 不是合法 JSON 对象" in asyncio.run(
        plugin.mc_do(event, action="go_to", params="{bad")
    )
    assert "params 必须是 JSON 对象" in asyncio.run(
        plugin.mc_do(event, action="go_to", params=["x"])
    )
    assert skills.calls == []

    out = asyncio.run(plugin.mc_do(event, action="dig_block", params={"x": 1, "y": 64, "z": 2}))
    assert out == "已执行动作 dig_block"
    assert skills.calls[-1] == ("run_do", "dig_block", {"x": 1, "y": 64, "z": 2}, "u-alice")

    out = asyncio.run(plugin.mc_do(event, action="go_to", params=json.dumps({"place": "松林站"})))
    assert out == "已执行动作 go_to"
    assert skills.calls[-1] == ("run_do", "go_to", {"place": "松林站"}, "u-alice")

    out = asyncio.run(plugin.mc_do(event, action="observe"))
    assert out == "已执行动作 observe"
    assert skills.calls[-1] == ("run_do", "observe", {}, "u-alice")


def test_mc_observe_validates_radius_and_dispatches():
    skills = FakeSkills()
    plugin = _plugin(skills=skills)
    event = FakeEvent()

    assert asyncio.run(plugin.mc_observe(event)) == "观察结果：在线"
    assert skills.calls[-1] == ("observe", 6.0, None)
    assert asyncio.run(plugin.mc_observe(event, radius=10)) == "观察结果：在线"
    assert skills.calls[-1] == ("observe", 10.0, None)
    assert asyncio.run(plugin.mc_observe(event, radius=10, block="Oak_Log")) == "观察结果：在线"
    assert skills.calls[-1] == ("observe", 10.0, "oak_log")
    assert "0–32" in asyncio.run(plugin.mc_observe(event, radius=0))
    assert "0–32" in asyncio.run(plugin.mc_observe(event, radius=33))
    assert "必须是数字" in asyncio.run(plugin.mc_observe(event, radius="far"))
    assert "方块名" in asyncio.run(plugin.mc_observe(event, block="oak log!"))
    assert "方块名" in asyncio.run(plugin.mc_observe(event, block="x" * 65))
    assert "必须是字符串" in asyncio.run(plugin.mc_observe(event, block=["oak_log"]))
    assert len(skills.calls) == 3


def test_mc_task_status_and_cancel_dispatch():
    skills = FakeSkills()
    plugin = _plugin(skills=skills)
    event = FakeEvent()

    assert asyncio.run(plugin.mc_task(event)) == "任务状态：running"
    assert skills.calls[-1] == ("task_status", None)
    assert asyncio.run(plugin.mc_task(event, action="status", task_id="t1")) == "任务状态：running"
    assert skills.calls[-1] == ("task_status", "t1")
    assert asyncio.run(plugin.mc_task(event, action="cancel", task_id="t1")) == "已叫停"
    assert skills.calls[-1] == ("stop", "t1")
    assert "未知 action" in asyncio.run(plugin.mc_task(event, action="explode"))
    assert skills.calls[-1] == ("stop", "t1")

    async def run_cancel_with_failing_signal():
        async def failing_signal():
            raise RuntimeError("send failed")

        plugin._last_stop_task = asyncio.create_task(failing_signal())
        return await plugin.mc_task(event, action="cancel")

    out = asyncio.run(run_cancel_with_failing_signal())
    assert "已叫停" in out and "请用 mc_task(action=status) 核对" in out

    assert asyncio.run(plugin.mc_task(event, action="append", text="顺便留点树苗")) == "已追加要求：顺便留点树苗"
    assert skills.calls[-1] == ("task_append", "顺便留点树苗", None)
    assert "缺少必需参数 text" in asyncio.run(plugin.mc_task(event, action="append"))
    steps = [{"task": "woodcut.gather", "params": {"count": 2}}]
    assert asyncio.run(plugin.mc_task(event, action="plan", plan=steps)) == "计划已更新：1 步"
    assert skills.calls[-1] == ("task_plan", steps, None, "")
    assert asyncio.run(plugin.mc_task(event, action="plan", plan=steps, text="把门口收拾一下")) == "计划已更新：1 步"
    assert skills.calls[-1] == ("task_plan", steps, None, "把门口收拾一下")
    assert asyncio.run(plugin.mc_task(event, action="plan", plan='[{"task":"woodcut.gather"}]')) == "计划已更新：1 步"
    assert "不是合法 JSON" in asyncio.run(plugin.mc_task(event, action="plan", plan="{"))
    assert "必须是步骤 JSON 数组" in asyncio.run(plugin.mc_task(event, action="plan", plan="{}"))
    assert "缺少 plan" in asyncio.run(plugin.mc_task(event, action="plan"))


def test_meta_tools_require_enabled_tools_and_character_control():
    event = FakeEvent()
    calls = (
        lambda p: asyncio.run(p.mc_actions(event)),
        lambda p: asyncio.run(p.mc_do(event, action="go_to", params={})),
        lambda p: asyncio.run(p.mc_observe(event)),
        lambda p: asyncio.run(p.mc_task(event)),
    )
    for call in calls:
        assert call(_plugin(skills=None)) == "角色控制未启用"
        assert call(_plugin(skills=FakeSkills(), tools_enabled=False)) == "MC Agent 工具已关闭"

def test_on_llm_request_hides_tools_by_character_control_and_link_state():
    event = FakeEvent()

    class ProbeSkills(FakeSkills):
        def __init__(self, status):
            super().__init__()
            self._status = status

        async def probe_status(self, timeout=1.0):
            return self._status

    connected = {"state": "connected", "connected": True}
    disconnected = {"state": "disconnected", "connected": False}

    def run(actor, *, skills_obj, link_connected=True):
        plugin = _plugin(actor=actor, skills=skills_obj, connected=link_connected)
        req = SimpleNamespace(
            system_prompt="BASE",
            func_tool=_toolset(
                "mc_status", "mc_place", "mc_actions", "mc_do",
                "mc_observe", "mc_task", "mc_command_exec", "other_tool",
            ),
        )
        asyncio.run(plugin.on_llm_request(event, req))
        return {t.name for t in req.func_tool.tools}

    # 角色控制未启用：只留只读查询，管理员也不再看到命令执行
    names = run(_actor(role="admin"), skills_obj=None)
    assert names == {"mc_status", "other_tool"}

    # 在线：按角色暴露全部（普通成员无命令执行）
    names = run(_actor(role="admin"), skills_obj=ProbeSkills(connected))
    assert names == {
        "mc_status", "mc_place", "mc_actions", "mc_do", "mc_observe",
        "mc_task", "mc_command_exec", "other_tool",
    }
    names = run(_actor(role="member"), skills_obj=ProbeSkills(connected))
    assert names == {
        "mc_status", "mc_place", "mc_actions", "mc_do", "mc_observe",
        "mc_task", "other_tool",
    }

    # 角色离线或链路未连接：只留状态/唤醒类工具
    names = run(_actor(role="admin"), skills_obj=ProbeSkills(disconnected))
    assert names == {"mc_status", "mc_do", "other_tool"}
    names = run(_actor(role="member"), skills_obj=ProbeSkills(connected), link_connected=False)
    assert names == {"mc_status", "mc_do", "other_tool"}


def test_mc_do_routes_legacy_role_actions():
    skills = FakeSkills()
    plugin = _plugin(skills=skills)
    event = FakeEvent()
    out = asyncio.run(plugin.mc_do(event, action="say", params={"text": "大家好"}))
    assert "已说：大家好" in out
    assert ("say", "大家好") in skills.calls
    out = asyncio.run(plugin.mc_do(event, action="stop", params={}))
    assert "已叫停" in out
    assert ("stop",) in skills.calls
    out = asyncio.run(plugin.mc_do(event, action="offline", params={"reason": "休息"}))
    assert "已主动下线休息" in out
    assert ("go_offline", "休息", "u-alice") in skills.calls
