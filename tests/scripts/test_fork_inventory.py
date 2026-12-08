"""scripts/fork_inventory.py: the fork-commit inventory check (Fork-Row: F33)."""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "fork_inventory", Path(__file__).resolve().parents[2] / "scripts" / "fork_inventory.py")
fi = importlib.util.module_from_spec(_SPEC)
sys.modules["fork_inventory"] = fi
_SPEC.loader.exec_module(fi)


def _git(path: Path, *args: str) -> str:
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "PATH": "/usr/bin:/bin", "HOME": str(path)}
    return subprocess.run(["git", "-C", str(path), *args], check=True, text=True,
                          capture_output=True, env=env).stdout.strip()


@pytest.fixture()
def repo(tmp_path: Path):
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "a.py").write_text("x = 1\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "upstream")
    _git(tmp_path, "tag", "up")
    return tmp_path


def _fork_commit(repo: Path, name: str, body: str, msg: str) -> str:
    (repo / name).write_text(body)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def _rows(repo: Path, text: str):
    (repo / "fork").mkdir(exist_ok=True)
    (repo / "fork" / "inventory.toml").write_text(text)
    return fi.load_inventory(fi.Repo(repo), None, "fork/inventory.toml")


def test_unmapped_commit_fails_and_trailer_maps(repo):
    sha = _fork_commit(repo, "b.py", "y = 2\n", "fork change")
    rows = _rows(repo, '[[row]]\nid="F1"\ntitle="t"\nstatus="retained"\ncommits=["%s"]\n' % sha[:10])
    probs, stats = fi.check(fi.Repo(repo), rows, "HEAD", "up")
    assert probs == [] and stats["mapped"] == 1
    sha2 = _fork_commit(repo, "c.py", "z = 3\n", "another")
    probs, _ = fi.check(fi.Repo(repo), rows, "HEAD", "up")
    assert any("unmapped fork commit" in p and sha2[:10] in p for p in probs)
    sha3 = _fork_commit(repo, "d.py", "w = 4\n", "third\n\nFork-Row: F1")
    probs, _ = fi.check(fi.Repo(repo), rows, "HEAD", "up")
    assert not any(sha3[:10] in p for p in probs)


def test_probe_and_retained_row_without_commit(repo):
    sha = _fork_commit(repo, "b.py", "needle = 1\n", "fork change")
    rows = _rows(repo, '[[row]]\nid="F1"\ntitle="t"\nstatus="retained"\ncommits=["%s"]\n'
                       'probes=[{file="b.py", re="needle", min=1}, {file="b.py", re="gone", min=1}]\n' % sha[:10])
    probs, _ = fi.check(fi.Repo(repo), rows, "HEAD", "up")
    assert probs == ["F1: probe /gone/ in b.py found 0 < 1"]
    rows = _rows(repo, '[[row]]\nid="F2"\ntitle="t"\nstatus="retained"\n')
    probs, _ = fi.check(fi.Repo(repo), rows, "HEAD", "up")
    assert any("owns no commit" in p for p in probs)


def test_preserve_detects_gone_behavior_and_shim_edits(repo):
    sha = _fork_commit(repo, "a.py", "x = 2\n", "fork edits a.py")
    rows = _rows(repo, '[[row]]\nid="F1"\ntitle="t"\nstatus="retained"\ncommits=["%s"]\npaths=["a.py"]\n' % sha[:10])
    assert fi.preserve(fi.Repo(repo), rows, "HEAD", "up") == []
    _git(repo, "tag", "same", "up")
    # candidate identical to the tag in the row's paths: the behavior is gone
    _git(repo, "checkout", "-q", "-b", "gone", "up")
    probs = fi.preserve(fi.Repo(repo), rows, "gone", "up")
    assert any("behavior is gone" in p for p in probs)
    # a tag whose a.py is a generated shim, and a fork that still edits it
    _git(repo, "checkout", "-q", "-b", "shimtag", "up")
    (repo / "a.py").write_text("# %s; do not edit.\n" % fi.SHIM_MARKER)
    _git(repo, "commit", "-qam", "upstream moves a.py")
    _git(repo, "tag", "up2")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "checkout", "-q", "-b", "cand", "main")
    probs = fi.preserve(fi.Repo(repo), rows, "cand", "up2")
    assert any("edits a generated shim" in p for p in probs)
