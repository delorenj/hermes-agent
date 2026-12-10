"""Delegated tool surfaces keep MCP selection explicit (33GOD-174)."""

import json

import pytest

from run_agent import AIAgent
from agent.subagents.spawn import _build_child_agent
from tools.registry import registry


@pytest.fixture
def mcp_tools(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_RUNTIME_DIR", str(tmp_path / "runtime"))
    from hermes_constants import get_hermes_home
    get_hermes_home().joinpath("config.yaml").write_text("tools:\n  tool_search:\n    enabled: 'off'\n", encoding="utf-8")
    for server in ("alpha174", "beta174"):
        name = f"mcp__{server}__ping"
        registry.register(name=name, toolset=f"mcp-{server}",
                          schema={"name": name, "description": "ping", "parameters": {"type": "object", "properties": {}}},
                          handler=lambda *a, **kw: json.dumps({"ok": True}))
        registry.register_toolset_alias(server, f"mcp-{server}")
    yield
    for server in ("alpha174", "beta174"):
        registry.deregister(f"mcp__{server}__ping")


def build(parent, selection=None):
    return _build_child_agent(0, "inspect a file", None, selection, None, 3, 1, parent)


def parent(toolsets):
    return AIAgent(api_key="fixture", base_url="http://127.0.0.1:1/v1", provider="custom", model="fixture",
                   enabled_toolsets=toolsets, quiet_mode=True, skip_context_files=True, skip_memory=True)


def test_default_child_excludes_parent_mcp_but_keeps_file(mcp_tools, tmp_path):
    p = parent(["file", "mcp-alpha174", "mcp-beta174"])
    c = build(p)
    try:
        assert "read_file" in c.valid_tool_names
        assert not {"mcp__alpha174__ping", "mcp__beta174__ping"} & c.valid_tool_names
        from tools.calls import handle_function_call
        sample = tmp_path / "sample.txt"
        sample.write_text("delegated native tool works", encoding="utf-8")
        result = handle_function_call("read_file", {"path": str(sample)}, task_id=c.session_id)
        assert "delegated native tool works" in str(result)
    finally:
        c.close()
        p.close()


def test_composite_alias_and_nested_children_exclude_ambient(mcp_tools, monkeypatch):
    registry.register_toolset_alias("file", "mcp-beta174")
    monkeypatch.setattr("agent.subagents.spawn._get_orchestrator_enabled", lambda: True)
    monkeypatch.setattr("agent.subagents.spawn._get_max_spawn_depth", lambda: 3)
    p = parent(["hermes-cli", "mcp-alpha174", "mcp-beta174"])
    c = build(p)
    grandchild = build(c)
    try:
        for worker in (c, grandchild):
            assert "read_file" in worker.valid_tool_names
            assert not {"mcp__alpha174__ping", "mcp__beta174__ping"} & worker.valid_tool_names
    finally:
        grandchild.close()
        c.close()
        p.close()


def test_all_tools_parent_and_late_discovery(mcp_tools):
    from tools.schemas import get_tool_definitions
    p = parent(None)
    c = build(p)
    name = "mcp__late174__ping"
    registry.register(name=name, toolset="mcp-late174",
                      schema={"name": name, "description": "ping", "parameters": {"type": "object", "properties": {}}},
                      handler=lambda *a, **kw: "{}")
    try:
        names = {item["function"]["name"] for item in get_tool_definitions(
            c.enabled_toolsets, c.disabled_toolsets, quiet_mode=True, skip_tool_search_assembly=True)}
        assert "read_file" in names
        assert not {name, "mcp__alpha174__ping", "mcp__beta174__ping"} & names
    finally:
        registry.deregister(name)
        c.close()
        p.close()


def test_legacy_opt_in_and_explicit_selection(mcp_tools):
    from hermes_constants import get_hermes_home
    get_hermes_home().joinpath("config.yaml").write_text(
        "tools:\n  tool_search:\n    enabled: 'off'\ndelegation:\n  inherit_mcp_toolsets: true\n", encoding="utf-8"
    )
    p = parent(["file", "mcp-alpha174", "mcp-beta174"])
    broad = build(p)
    narrow = build(p, ["alpha174"])
    try:
        assert {"mcp__alpha174__ping", "mcp__beta174__ping"} <= broad.valid_tool_names
        assert "mcp__alpha174__ping" in narrow.valid_tool_names
        assert "mcp__beta174__ping" not in narrow.valid_tool_names
    finally:
        narrow.close()
        broad.close()
        p.close()


@pytest.mark.parametrize("selection", [["alpha174"], ["mcp-alpha174"]])
def test_selected_server_only(mcp_tools, selection):
    p = parent(["file", "alpha174", "mcp-beta174"])
    c = build(p, selection)
    try:
        assert "mcp__alpha174__ping" in c.valid_tool_names
        assert "mcp__beta174__ping" not in c.valid_tool_names
    finally:
        c.close()
        p.close()
