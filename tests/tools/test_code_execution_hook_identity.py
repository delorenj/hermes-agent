"""Tool calls made from inside an execute_code cell fire pre_tool_call hooks under the calling
conversation's identity (#145870): without it a hook sees ``session_id=""`` and, in a
multiplexed gateway, can only fall back to the process-wide HERMES_SESSION_ID of whichever
conversation bound a turn last."""

import json
from unittest.mock import patch

import pytest

from tools.calls import handle_function_call
from tools.code_execution_rpc import _default_dispatch
from tools.code_kernel import shutdown_all_kernels


@pytest.fixture(autouse=True)
def _local_kernel(monkeypatch):
    monkeypatch.setenv("TERMINAL_ENV", "local")
    # The live install's checkout sits inside the real hermes home, so the runtime-venv probe
    # would read ~/.hermes/manifest.json (home_io_guard refuses it). A plain checkout has none.
    monkeypatch.setattr("tools.environments.local_pythonpath._validated_runtime_venv", lambda env: None)
    shutdown_all_kernels()
    with patch("tools.code_execution_tool._load_config", return_value={"mode": "strict", "timeout": 30}):
        yield
    shutdown_all_kernels()


@pytest.fixture
def hook_calls():
    calls = []

    def _record(tool_name, args, **hook_kwargs):
        calls.append((tool_name, hook_kwargs))
        return None, None

    with patch("hermes_cli.plugins._dispatch_pre_tool_call_hooks", side_effect=_record):
        yield calls


@pytest.fixture
def post_calls(monkeypatch):
    """Every post_tool_call that actually fires (the suppression gate runs before this)."""
    from hermes_cli import lifecycle

    posts = []
    monkeypatch.setattr(lifecycle, "has_hook", lambda name: name == "post_tool_call")
    monkeypatch.setattr(lifecycle, "invoke_hook",
                        lambda name, **kw: posts.append((kw["tool_name"], kw)) or [])
    return posts


def _nested(calls, tool):
    return [kw for name, kw in calls if name == tool]


# --- DW-56: a call made inside an execute_code script is its own call ----------------------------
# It gets a real, unique id derived from the outer call (``<outer id>#nested-<n>``), carries the
# outer api_request_id, and reports its own post_tool_call even though the sequential executor
# suppresses the post hook for the execute_code call it owns. Before: tool_call_id "" on the pre
# hook and no post hook at all, so a hook observer could never pair the two and synthesized ids
# that collided for identical calls.

def _write_twice(target):
    # Identical calls on purpose: an input-derived id would collide; the derived id must not.
    return (f"from hermes_tools import write_file\n"
            f"write_file({str(target)!r}, 'same\\n')\n"
            f"write_file({str(target)!r}, 'same\\n')\n"
            "print('ok')")


def test_nested_calls_in_a_local_cell_get_unique_ids_and_their_own_post_hook(tmp_path, hook_calls, post_calls):
    from tools import calls as model_tools

    target = tmp_path / "out.txt"
    with model_tools.suppress_post_tool_call_hook():  # what agent/tool_executor.py does for the outer call
        result = json.loads(handle_function_call(
            "execute_code", {"code": _write_twice(target)}, task_id="task-A", tool_call_id="call-X",
            session_id="sess-A", turn_id="turn-A", api_request_id="req-A", conversation_id="conv-A",
            enabled_tools=["execute_code", "write_file"]))

    assert result["status"] == "success", result
    assert target.read_text(encoding="utf-8") == "same\n"
    pre = _nested(hook_calls, "write_file")
    assert [kw["tool_call_id"] for kw in pre] == ["call-X#nested-1", "call-X#nested-2"]
    assert {kw["api_request_id"] for kw in pre} == {"req-A"}
    # Each nested call closes under the same id its pre hook carried; the outer execute_code post
    # stays the executor's (suppressed here), so it is not fired twice.
    assert [(name, kw["tool_call_id"]) for name, kw in post_calls] == [
        ("write_file", "call-X#nested-1"), ("write_file", "call-X#nested-2")]
    assert {kw["session_id"] for _, kw in post_calls} == {"sess-A"}


def test_outer_post_fires_once_when_handle_function_call_owns_it(tmp_path, hook_calls, post_calls):
    # The concurrent executor path does not suppress: handle_function_call emits the outer post.
    target = tmp_path / "out.txt"
    result = json.loads(handle_function_call(
        "execute_code", {"code": _write_twice(target)}, task_id="task-B", tool_call_id="call-Y",
        session_id="sess-B", turn_id="turn-B", enabled_tools=["execute_code", "write_file"]))

    assert result["status"] == "success", result
    assert [(name, kw["tool_call_id"]) for name, kw in post_calls] == [
        ("write_file", "call-Y#nested-1"), ("write_file", "call-Y#nested-2"), ("execute_code", "call-Y")]


def test_remote_rpc_dispatch_derives_ids_from_the_call_its_thread_was_started_under(tmp_path, hook_calls, post_calls):
    # The remote routes serve RPC from a thread wrapped with propagate_context_to_thread at cell
    # start; the enclosing call travels with that snapshot like the approval context does.
    import threading

    from tools import calls as model_tools
    from tools.thread_context import propagate_context_to_thread

    target = tmp_path / "note.txt"
    target.write_text("hello\n", encoding="utf-8")
    out = []
    dispatch = _default_dispatch("task-R", "sess-R", "turn-R", "conv-R")
    with model_tools.suppress_post_tool_call_hook(), model_tools.enclosing_tool_call("call-R", "req-R"):
        worker = threading.Thread(target=propagate_context_to_thread(
            lambda: out.extend(dispatch("read_file", {"path": str(target)}) for _ in range(2))))
    worker.start()
    worker.join(timeout=30)

    assert len(out) == 2 and all("hello" in json.loads(r)["content"] for r in out)
    pre = _nested(hook_calls, "read_file")
    assert [kw["tool_call_id"] for kw in pre] == ["call-R#nested-1", "call-R#nested-2"]
    assert {kw["api_request_id"] for kw in pre} == {"req-R"}
    assert [kw["tool_call_id"] for _, kw in post_calls] == ["call-R#nested-1", "call-R#nested-2"]


def test_nested_call_in_a_local_cell_carries_the_outer_session_and_turn(tmp_path, hook_calls):
    target = tmp_path / "note.txt"
    target.write_text("hello\n", encoding="utf-8")
    code = f"from hermes_tools import read_file\nprint(read_file({str(target)!r})['content'])"

    result = json.loads(handle_function_call(
        "execute_code", {"code": code}, task_id="task-A", session_id="sess-A", turn_id="turn-A",
        conversation_id="conv-A", enabled_tools=["execute_code", "read_file"]))

    assert result["status"] == "success", result
    nested = _nested(hook_calls, "read_file")
    assert len(nested) == 1
    assert nested[0]["session_id"] == "sess-A"
    assert nested[0]["turn_id"] == "turn-A"
    assert nested[0]["conversation_id"] == "conv-A"


def test_nested_call_over_the_remote_rpc_dispatch_carries_the_outer_session_and_turn(tmp_path, hook_calls):
    target = tmp_path / "note.txt"
    target.write_text("hello\n", encoding="utf-8")

    dispatch = _default_dispatch("task-A", "sess-A", "turn-A", "conv-A")
    assert "hello" in json.loads(dispatch("read_file", {"path": str(target)}))["content"]

    nested = _nested(hook_calls, "read_file")
    assert len(nested) == 1
    assert nested[0]["session_id"] == "sess-A"
    assert nested[0]["turn_id"] == "turn-A"
    assert nested[0]["conversation_id"] == "conv-A"


@pytest.mark.parametrize("route", ["kernel", "per_call"])
def test_both_remote_routes_hand_the_outer_identity_to_the_rpc_dispatch(route, monkeypatch):
    import inspect
    from contextlib import ExitStack

    from tests.tools.test_code_kernel_remote import ScriptedEnv, _cell, _spawn_ok_handlers
    from tools import code_execution_rpc
    from tools.code_kernel_remote import shutdown_all_remote_kernels

    real, seen = code_execution_rpc._default_dispatch, []

    def _recording(*args, **kwargs):
        seen.append(inspect.signature(real).bind(*args, **kwargs).arguments)
        return real(*args, **kwargs)

    handlers = [("command -v python3", lambda c: {"output": "OK\n", "returncode": 0})]
    if route == "kernel":
        handlers += _spawn_ok_handlers([_cell(stdout="ran\n")])
    monkeypatch.setenv("TERMINAL_ENV", "ssh")
    with ExitStack() as stack:
        stack.callback(shutdown_all_remote_kernels)
        stack.enter_context(patch("tools.code_execution_tool._get_or_create_env",
                                  return_value=(ScriptedEnv(handlers), "ssh")))
        stack.enter_context(patch("tools.code_execution_tool._remote_write"))
        stack.enter_context(patch("tools.code_kernel_remote._remote_write"))
        stack.enter_context(patch.object(code_execution_rpc, "_default_dispatch", side_effect=_recording))
        if route == "per_call":
            stack.enter_context(patch("tools.code_kernel_remote.execute_in_remote_kernel", return_value=None))
        result = json.loads(handle_function_call(
            "execute_code", {"code": "print(1)"}, task_id="task-A", session_id="sess-A", turn_id="turn-A",
            conversation_id="conv-A", enabled_tools=["execute_code", "read_file"]))

    assert result["status"] == "success", result
    assert [(a["session_id"], a["turn_id"], a["conversation_id"]) for a in seen] == [("sess-A", "turn-A", "conv-A")]
