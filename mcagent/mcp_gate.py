"""Thin policy gate for externally provided MCP tools.

AstrBot connects MCP servers itself (``data/mcp_server.json``) and exposes
their tools to the model as ``mcp__<server>__<tool>``.  This module only
decides which of those tools may be visible to a given request; it does not
implement any protocol, discovery or tool logic.
"""

from __future__ import annotations

from typing import Any

MCP_TOOL_PREFIX = "mcp__"


def _tool_server_and_name(tool: Any) -> tuple[str | None, str | None]:
    server = getattr(tool, "mcp_server_name", None)
    original = getattr(tool, "mcp_tool", None)
    original_name = getattr(original, "name", None) if original is not None else None
    if isinstance(server, str) and server and isinstance(original_name, str) and original_name:
        return server, original_name
    raw_name = str(getattr(tool, "name", "") or "")
    if not raw_name.startswith(MCP_TOOL_PREFIX):
        return None, None
    parts = raw_name.split("__", 2)
    if len(parts) != 3 or not parts[1] or not parts[2]:
        return None, None
    return parts[1], parts[2]


def apply_mcp_policy(func_tool: Any, mcp_config: Any, *, is_admin: bool) -> list[str]:
    """Remove MCP tools not permitted by ``mcp_config`` and return their names.

    Disabled config leaves the tool set untouched.  Enabled config is an
    allowlist: unlisted servers, unlisted tools for a listed server, malformed
    MCP tool names and admin-only servers on non-admin requests are removed
    (fail-closed).
    """

    if mcp_config is None or not bool(getattr(mcp_config, "enabled", False)):
        return []
    servers = {
        str(getattr(item, "name", "") or ""): item
        for item in (getattr(mcp_config, "servers", None) or [])
    }
    removed: list[str] = []
    for tool in list(getattr(func_tool, "tools", []) or []):
        name = str(getattr(tool, "name", "") or "")
        if not name.startswith(MCP_TOOL_PREFIX):
            continue
        server, tool_name = _tool_server_and_name(tool)
        policy = servers.get(server) if server else None
        allowed = policy is not None and tool_name in tuple(getattr(policy, "allow_tools", ()) or ())
        if allowed and bool(getattr(policy, "admin_only", True)) and not is_admin:
            allowed = False
        if not allowed:
            func_tool.remove_tool(name)
            removed.append(name)
    return removed
