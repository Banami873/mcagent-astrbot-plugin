"""外部 MCP 工具策略门：只决定模型本轮能看到哪些 mcp__ 工具。"""

from types import SimpleNamespace

import pytest

from mcagent.config import ConfigError, load_config
from mcagent.mcp_gate import apply_mcp_policy
from tests.conftest import make_raw


class _ToolSet:
    def __init__(self, tools):
        self.tools = list(tools)

    def remove_tool(self, name):
        self.tools = [t for t in self.tools if t.name != name]


def _tool(name, *, server=None, original=None):
    tool = SimpleNamespace(name=name)
    if server is not None:
        tool.mcp_server_name = server
    if original is not None:
        tool.mcp_tool = SimpleNamespace(name=original)
    return tool


def _cfg(*servers, enabled=True):
    return SimpleNamespace(
        enabled=enabled,
        servers=[
            SimpleNamespace(name=name, allow_tools=tuple(tools), admin_only=admin_only)
            for name, tools, admin_only in servers
        ],
    )


def test_disabled_leaves_all_tools_untouched():
    toolset = _ToolSet([_tool("mcp__community__observe"), _tool("mc_status")])
    removed = apply_mcp_policy(toolset, _cfg(("community", ["observe"], True), enabled=False), is_admin=False)
    assert removed == []
    assert {t.name for t in toolset.tools} == {"mcp__community__observe", "mc_status"}


def test_enabled_is_fail_closed_allowlist():
    toolset = _ToolSet(
        [
            _tool("mcp__community__observe"),
            _tool("mcp__community__dig"),
            _tool("mcp__other__observe"),
            _tool("mcp__broken"),
            _tool("mc_status"),
        ]
    )
    removed = apply_mcp_policy(
        toolset,
        _cfg(("community", ["observe"], True)),
        is_admin=True,
    )
    assert set(removed) == {"mcp__community__dig", "mcp__other__observe", "mcp__broken"}
    assert {t.name for t in toolset.tools} == {"mcp__community__observe", "mc_status"}


def test_admin_only_hides_from_members_but_open_server_is_visible():
    toolset = _ToolSet([_tool("mcp__community__observe"), _tool("mcp__public__status")])
    cfg = _cfg(("community", ["observe"], True), ("public", ["status"], False))
    removed = apply_mcp_policy(toolset, cfg, is_admin=False)
    assert removed == ["mcp__community__observe"]
    assert {t.name for t in toolset.tools} == {"mcp__public__status"}


def test_allowlist_matches_original_tool_name_when_present():
    toolset = _ToolSet([_tool("mcp__community__long_tool_name_abc123", server="community", original="long.tool/name")])
    cfg = _cfg(("community", ["long.tool/name"], True))
    assert apply_mcp_policy(toolset, cfg, is_admin=True) == []
    assert len(toolset.tools) == 1


def test_config_defaults_and_parsing():
    cfg = load_config(make_raw(), env={})
    assert cfg.mcp.enabled is False
    assert cfg.mcp.servers == []

    raw = make_raw(
        mcp={
            "enabled": True,
            "servers": [
                {"name": "community", "allow_tools": ["observe"], "admin_only": True},
                {"name": "public", "allow_tools": "status,look"},
            ],
        }
    )
    cfg = load_config(raw, env={})
    assert cfg.mcp.enabled is True
    assert [s.name for s in cfg.mcp.servers] == ["community", "public"]
    assert cfg.mcp.servers[0].allow_tools == ("observe",)
    assert cfg.mcp.servers[0].admin_only is True
    assert cfg.mcp.servers[1].allow_tools == ("status", "look")
    assert cfg.mcp.servers[1].admin_only is True


def test_config_rejects_bad_servers():
    with pytest.raises(ConfigError, match="name"):
        load_config(make_raw(mcp={"servers": [{"allow_tools": ["x"]}]}), env={})
    with pytest.raises(ConfigError, match="重复"):
        load_config(
            make_raw(mcp={"servers": [{"name": "a"}, {"name": "a"}]}),
            env={},
        )
    with pytest.raises(ConfigError, match="列表"):
        load_config(make_raw(mcp={"servers": {"name": "a"}}), env={})
