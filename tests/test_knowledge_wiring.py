import asyncio
from types import SimpleNamespace

from mcagent.knowledge import KnowledgeService
from mcagent.state import StateStore
from test_wake_flow import _load_plugin_main


def _make(tmp_path):
    st = StateStore(tmp_path / "mono-a.sqlite3")
    kb = KnowledgeService(st)
    kb.sync_snapshot("default", "1", "26.3", [
        {"result": "minecraft:hopper", "count": 1, "ingredients": [
            {"item": "minecraft:iron_ingot", "count": 5},
            {"item": "minecraft:chest", "count": 1},
        ]},
    ])
    return kb, st


def _plugin(kb, inv=None, role="admin"):
    actor = SimpleNamespace(role=role, user_id="u1")

    async def _inv():
        return inv or {}

    return SimpleNamespace(
        cfg=SimpleNamespace(features=SimpleNamespace(knowledge=True)),
        knowledge=kb,
        _knowledge_server_id="default",
        _authorize_tool=lambda event: (actor, None),
        _knowledge_inventory=_inv,
    )


def test_knowledge_tool_recipe_missing_and_experience(tmp_path):
    main = _load_plugin_main()
    kb, st = _make(tmp_path)
    try:
        plugin = _plugin(kb, inv={"minecraft:iron_ingot": 2})
        event = object()

        def call(**kw):
            return asyncio.run(main.MCAgentPlugin.mc_knowledge(plugin, event, **kw))

        out = call(action="recipe", item="hopper")
        assert "minecraft:iron_ingot×5" in out and "minecraft:chest×1" in out and "local_snapshot" in out
        out = call(action="missing", item="hopper", count=1)
        assert "minecraft:iron_ingot 缺 3" in out and "minecraft:chest 缺 1" in out
        out = call(action="remember", question="熔炉能烧什么", answer="煤炭可以")
        assert "已确认经验" in out
        out = call(action="experience", question="熔炉能烧什么")
        assert "煤炭可以" in out and "已确认经验" in out
        assert "无法确认" in call(action="recipe", item="diamond_pickaxe")

        member = _plugin(kb, role="member")
        out = asyncio.run(main.MCAgentPlugin.mc_knowledge(member, event, action="remember", question="小麦", answer="种子"))
        assert "待确认" in out
        assert "没有找到" in call(action="experience", question="不存在的问题")
        assert "拒绝" in call(action="bogus")

        off = SimpleNamespace(
            cfg=SimpleNamespace(features=SimpleNamespace(knowledge=False)),
            knowledge=kb,
            _knowledge_server_id="default",
            _authorize_tool=lambda e: (SimpleNamespace(role="member"), None),
        )
        assert "未启用" in asyncio.run(main.MCAgentPlugin.mc_knowledge(off, event, action="recipe", item="hopper"))
    finally:
        st.close()
