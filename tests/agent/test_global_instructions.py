import hashlib
from types import SimpleNamespace

import pytest

from agent.global_instructions import build_global_instructions


@pytest.fixture(autouse=True)
def local_context(monkeypatch):
    monkeypatch.setattr("agent.safe_worker_policy.safe_worker_enabled", lambda: False)
    monkeypatch.setattr("tools.context.host_feature_enabled", lambda feature: True)


def test_ordered_fallback_stale_missing_and_recovery(tmp_path):
    source = tmp_path / "source.md"
    edition = tmp_path / "edition.md"
    source.write_text("full original")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    edition.write_text(f"<!-- source-sha256: {source} {digest} -->\nshort instructions")
    entries = [[str(edition), str(source)]]
    assert "short instructions" in build_global_instructions(entries)
    source.write_text("full changed")
    result = build_global_instructions(entries)
    assert "full changed" in result and "short instructions" not in result
    edition.unlink()
    assert "full changed" in build_global_instructions(entries)


def test_multiple_entries_and_bad_config(tmp_path, caplog):
    one, two = tmp_path / "one", tmp_path / "two"
    one.write_text("first directive")
    two.write_text("second directive")
    assert build_global_instructions([str(one), str(two)]).index("first directive") < build_global_instructions([str(one), str(two)]).index("second directive")
    assert build_global_instructions([[str(tmp_path / "missing")]]) == ""
    assert "No usable" in caplog.text
    assert build_global_instructions("not a list") == ""


def test_malformed_marker_falls_back(tmp_path):
    invalid, source = tmp_path / "invalid", tmp_path / "source"
    invalid.write_text("<!-- source-sha256: malformed -->\nunsafe stale edition")
    source.write_text("full instructions")
    result = build_global_instructions([[str(invalid), str(source)]])
    assert "full instructions" in result and "unsafe stale" not in result


def test_hosted_and_safe_worker_never_load(tmp_path, monkeypatch):
    path = tmp_path / "global"
    path.write_text("private host instructions")
    monkeypatch.setattr("agent.safe_worker_policy.safe_worker_enabled", lambda: True)
    assert build_global_instructions([str(path)]) == ""
    monkeypatch.setattr("agent.safe_worker_policy.safe_worker_enabled", lambda: False)
    monkeypatch.setattr("tools.context.host_feature_enabled", lambda feature: False)
    assert build_global_instructions([str(path)]) == ""


def test_main_and_workspace_child_receive_global(tmp_path, monkeypatch):
    from agent import prompt_builder as pb
    from agent.system_prompt import _context_files_part
    from agent.subagents.progress import _build_child_system_prompt
    global_file = tmp_path / "global.md"
    global_file.write_text("distinct global test rule")
    monkeypatch.setattr(pb, "build_context_files_prompt", lambda **kwargs: "project rules")
    agent = SimpleNamespace(skip_context_files=False, _global_instruction_files=[str(global_file)], platform="cli")
    assert "distinct global test rule" in " ".join(_context_files_part(agent, None, False))
    monkeypatch.setattr(pb, "_config_readonly", lambda _: {"agent": {"global_instruction_files": [str(global_file)]}})
    assert "distinct global test rule" in _build_child_system_prompt(workspace_path=str(tmp_path))
    assert "distinct global test rule" not in _build_child_system_prompt(workspace_path=None)
    agent.skip_context_files = True
    assert _context_files_part(agent, None, False) == []
