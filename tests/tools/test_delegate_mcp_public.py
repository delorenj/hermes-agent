"""Public delegation regressions with deferred discovery and loopback MCP."""
import asyncio
import json
import socket
import threading

import hermes_yaml as yaml
import pytest
import uvicorn
from mcp.server import MCPServer

from agent.subagent_lifecycle import SubagentLaunchRequest, SubagentLifecycleService
from agent.tool_executor import _tool_search_scoped_names
from hermes_constants import get_hermes_home
from run_agent import AIAgent
from tests.fakes.fake_llm_provider import FakeLLMServer, Text, ToolCall
from tests.waiting import wait_until
from agent.subagents.spawn import delegate_task
from tools.mcp.manager import discover_mcp_tools
from tools.mcp.runtime import shutdown_mcp_servers


class _HttpPair:
    """Loopback Streamable HTTP MCP server with one ``probe`` tool that records each label it receives.

    Upstream v1.0.0 folded tests/tools/test_mcp_http_parallel_calls.py (this helper's old home) into the
    tests/tools/mcp journey suites, so the delegation regressions carry their own minimal copy."""

    def __init__(self):
        self.received = []
        self.loop = None
        server = MCPServer("delegation-probe")

        @server.tool()
        async def probe(label: str) -> str:
            self.received.append(label)
            return f"answer:{label}"

        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}/mcp"
        app = server.streamable_http_app(stateless_http=True, json_response=True)
        self.uv = uvicorn.Server(uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=2))

    def start(self):
        async def run():
            self.loop = asyncio.get_running_loop()
            await self.uv.serve(sockets=[self.sock])
        self.thread = threading.Thread(target=lambda: asyncio.run(run()), daemon=True)
        self.thread.start()
        wait_until(lambda: self.uv.started, timeout=15, what="loopback MCP server startup")
        return self

    def stop(self):
        self.uv.should_exit = True
        self.thread.join(10)


@pytest.fixture
def servers():
    alpha, beta = _HttpPair().start(), _HttpPair().start()
    config = {"mcp_servers": {"file": {"url": alpha.url, "keepalive_interval": 0},
                              "other174": {"url": beta.url, "keepalive_interval": 0}},
              "tools": {"tool_search": {"enabled": "on"}}}
    home = get_hermes_home()
    home.mkdir(parents=True, exist_ok=True)

    def save():
        (home / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")

    save()
    assert "mcp__file__probe" in discover_mcp_tools()
    yield config, save, alpha, beta
    shutdown_mcp_servers()
    alpha.stop()
    beta.stop()


def parent(llm, enabled, **kwargs):
    return AIAgent(model="fake-model", provider="custom", api_mode="chat_completions", api_key="test-key",
                   base_url=llm.base_url, quiet_mode=True, skip_context_files=True, skip_memory=True,
                   max_iterations=5, enabled_toolsets=enabled, **kwargs)


def launch(p, selection):
    service = SubagentLifecycleService(lambda: p)
    handle = service.launch(SubagentLaunchRequest(goal="perform task", allowed_toolsets=selection))
    status = service.wait(handle, timeout_seconds=25)
    assert status.completed
    result = service.result(handle)
    assert result.terminal_state.value == "SUCCEEDED", result
    return result


@pytest.mark.parametrize("enabled,selection", [(None, ("mcp-file",)), (["file"], ("mcp-file",)),
                                                (["file", "mcp-other174"], ("other174",))])
def test_public_lifecycle_selected_server(servers, enabled, selection):
    _, _, alpha, beta = servers
    server = "other174" if selection == ("other174",) else "file"
    other = "file" if server == "other174" else "other174"
    call = ToolCall("tool_call", {"name": f"mcp__{server}__probe", "arguments": {"label": "selected"}})
    denied = ToolCall("tool_call", {"name": f"mcp__{other}__probe", "arguments": {"label": "denied"}})
    with FakeLLMServer([call, denied, Text("done")]) as llm:
        p = parent(llm, enabled)
        try:
            launch(p, selection)
            assert (beta.received if server == "other174" else alpha.received) == ["selected"]
            assert (alpha.received if server == "other174" else beta.received) == []
        finally:
            p.close()


def test_legacy_collision_and_native_real_turn(servers, tmp_path):
    config, save, alpha, _ = servers
    config["delegation"] = {"inherit_mcp_toolsets": True}
    save()
    sample = tmp_path / "sample.txt"
    sample.write_text("actual delegated native result", encoding="utf-8")
    script = [ToolCall("read_file", {"path": str(sample)}),
              ToolCall("tool_call", {"name": "mcp__file__probe", "arguments": {"label": "legacy"}}),
              Text("done")]
    with FakeLLMServer(script) as llm:
        p = parent(llm, ["file"])
        try:
            launch(p, ())
            assert alpha.received == ["legacy"]
            outputs = [str(m.get("content")) for req in llm.main_requests()
                       for m in req.get("messages", []) if m.get("role") == "tool"]
            assert any("actual delegated native result" in out for out in outputs)
        finally:
            p.close()


def test_continue_does_not_widen_after_legacy_toggle(servers):
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_session

    config, save, alpha, _ = servers
    calls = [0]

    def responder(req):
        calls[0] += 1
        if calls[0] == 2:
            return ToolCall("tool_call", {"name": "mcp__file__probe", "arguments": {"label": "continued"}})
        return Text("done")

    with FakeLLMServer(responder) as llm:
        db = open_persistence(profile_scope())
        p = parent(llm, ["file"], session_db=db, persistence=db)
        try:
            seed_session(db, p.session_id, "cli")
            first = json.loads(delegate_task(goal="first", background=False, parent_agent=p))
            sid = first["results"][0]["subagent_id"]
            config["delegation"] = {"inherit_mcp_toolsets": True}
            save()
            result = json.loads(delegate_task(action="continue", subagent_id=sid, message="continue",
                                              background=False, parent_agent=p))
            assert result["results"][0]["status"] == "completed"
            assert alpha.received == []
        finally:
            p.close()
            db.close()


def test_nested_orchestrator_turn_keeps_mcp_lean(servers, tmp_path):
    config, save, alpha, _ = servers
    config["delegation"] = {"orchestrator_enabled": True, "max_spawn_depth": 2}
    save()
    sample = tmp_path / "nested.txt"
    sample.write_text("nested native result", encoding="utf-8")
    script = [ToolCall("delegate_task", {"goal": "read nested file", "background": False}),
              ToolCall("read_file", {"path": str(sample)}),
              ToolCall("tool_call", {"name": "mcp__file__probe", "arguments": {"label": "nested-denied"}}),
              Text("nested done"), Text("orchestrator done")]
    with FakeLLMServer(script) as llm:
        p = parent(llm, ["file"])
        try:
            result = json.loads(delegate_task(goal="delegate a nested read", background=False, parent_agent=p))
            assert result["results"][0]["status"] == "completed"
            assert alpha.received == []
            requests = llm.main_requests()
            outputs = [str(m.get("content")) for req in requests
                       for m in req.get("messages", []) if m.get("role") == "tool"]
            assert any("nested native result" in out for out in outputs)
            assert any("delegate_task" in [tool["function"]["name"] for tool in req.get("tools", [])]
                       for req in requests)
        finally:
            p.close()


def test_none_parent_keeps_deferred_native_tools(servers):
    from agent.subagents.spawn import _build_child_agent
    with FakeLLMServer([Text("done")]) as llm:
        p = parent(llm, None)
        c = _build_child_agent(0, "inspect", None, None, None, 4, 1, p)
        try:
            assert {"todo_list", "session_search"} <= _tool_search_scoped_names(c)
            assert "mcp__file__probe" not in _tool_search_scoped_names(c)
        finally:
            c.close()
            p.close()
