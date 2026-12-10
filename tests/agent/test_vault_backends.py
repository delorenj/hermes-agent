"""Invariants for external password-manager vault backends (1Password / Bitwarden).

Two contracts that must never regress:
1. A locked manager never prompts where nobody can answer (cron/headless) and never leaks a
   value: browser_vault_list reports it under ``locked``, browser_vault_fill refuses.
2. The unlock path hands the master password to the manager CLI through its documented
   non-interactive channel (bw: ``--passwordenv`` on the CHILD env only — never argv, never our
   process env), keeps just the session token in memory scoped to the profile, and a fill then
   routes by handle prefix through the real subprocess path. Locking forgets the token.
"""

from __future__ import annotations

import json
import os
import stat
from unittest.mock import patch

import pytest

from agent.vault_backends import unlock as unlock_mod
from agent.vault_backends.bitwarden import BitwardenLoginBackend

# A stand-in `bw` that mimics the three commands the backend uses and the real CLI's password contract
# (bw 2026.x rejects a piped password: "Master password is required"; it reads --passwordenv <VAR>).
# It records argv + stdin + the named env var so the test can prove where the master password travelled.
# (No env passthrough: the backend's allowlisted child env is part of what is under test.)
_FAKE_BW = r'''#!/usr/bin/env python3
import json, os, sys
log = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "bw.log"), "a")
argv = sys.argv[1:]
stdin = sys.stdin.read() if not sys.stdin.isatty() else ""
pw_env = argv[argv.index("--passwordenv") + 1] if "--passwordenv" in argv else None
log.write(json.dumps({"argv": argv, "stdin": stdin, "BW_SESSION": os.environ.get("BW_SESSION"),
                      "pw": os.environ.get(pw_env) if pw_env else None}) + "\n")
if argv[:2] == ["unlock", "--raw"]:
    if pw_env is None:
        sys.stderr.write("Master password is required. Try again in interactive mode or provide a password file or environment variable.\n"); sys.exit(1)
    if os.environ.get(pw_env) != "correct horse":
        sys.stderr.write("Invalid master password.\n"); sys.exit(1)
    print("SESSION-TOKEN-123"); sys.exit(0)
if os.environ.get("BW_SESSION") != "SESSION-TOKEN-123":
    sys.stderr.write("Vault is locked.\n"); sys.exit(1)
if argv[:2] == ["list", "items"]:
    print(json.dumps([{"id": "abc", "type": 1, "name": "Example", "creationDate": "2026-01-01T00:00:00Z",
                       "login": {"username": "jane@example.com", "uris": [{"uri": "https://example.com/login"}]}},
                      {"id": "note", "type": 2, "name": "Secure note"}])); sys.exit(0)
if argv[:2] == ["get", "password"]:
    print("plain sentence nobody would flag 7"); sys.exit(0)
sys.exit(2)
'''


pytestmark = pytest.mark.platforms("posix")  # fake bw is a shebang script; the backend under test is host-agnostic


@pytest.fixture
def fake_bw(tmp_path, monkeypatch):
    exe = tmp_path / "bw"
    exe.write_text(_FAKE_BW, encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "bw.log"  # the backend runs bw with an allowlisted env, so the fake logs beside itself
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    unlock_mod.lock()
    yield exe, log
    unlock_mod.lock()


def _enabled(exe):
    """The tool late-imports ``enabled_backends`` from the package facade; ``backend_for_handle`` reads
    the sibling's own binding — patch both so the fake is the only backend anywhere."""
    backend = BitwardenLoginBackend({"enabled": True, "binary_path": str(exe)})
    return patch("agent.vault_backends.base.enabled_backends", return_value=[backend]), backend


def test_locked_manager_is_reported_not_prompted_when_headless(fake_bw, monkeypatch):
    exe, log = fake_bw
    from tools.browser_vault_tool import browser_vault_fill, browser_vault_list

    patcher, backend = _enabled(exe)
    monkeypatch.setenv("HERMES_CRON_SESSION", "1")  # headless: nobody can answer a prompt
    unlock_mod.set_unlock_prompt_callback(lambda *_: "correct horse")  # even a wired prompt must not fire
    try:
        with patcher, patch("agent.vault_backends.enabled_backends", return_value=[backend]):
            listed = json.loads(browser_vault_list())
            assert listed["items"] == []
            assert listed["locked"] == [{"backend": "bitwarden", "display_name": "Bitwarden",
                                         "unlock": "unavailable_in_this_session"}]
            filled = json.loads(browser_vault_fill("bw:abc", task_id="t"))
            assert filled["success"] is False and filled["error_type"] == "unlock_unavailable"
    finally:
        unlock_mod.set_unlock_prompt_callback(None)
    assert not log.exists(), "bw must not be invoked at all while locked in a headless session"
    assert not unlock_mod.is_unlocked("bitwarden")


def test_unlock_uses_vendor_passwordenv_contract_then_fill_routes_by_prefix(fake_bw):
    exe, log = fake_bw
    from tools.browser_vault_tool import browser_vault_fill, browser_vault_list

    patcher, backend = _enabled(exe)
    prompts = []

    def prompt(name, display):
        prompts.append((name, display))
        return "correct horse"

    unlock_mod.set_unlock_prompt_callback(prompt)
    try:
        with patcher, patch("agent.vault_backends.enabled_backends", return_value=[backend]), \
             patch("tools.browser_vault_tool._current_page_origin", return_value="https://example.com"), \
             patch("tools.browser_vault_tool._eval_js", return_value={"success": True, "result": json.dumps([
                 {"tag": "input", "type": "password", "name": "password", "id": "pw", "autocomplete": "current-password",
                  "visible": True}])}), \
             patch("tools.browser_vault_tool._eval_js_secret", side_effect=lambda task_id, expr: {
                 "success": True, "result": json.dumps(
                     {"landed": 1, "reverted": 0, "missing": []} if "reverted" in expr else {"filled": 1})}) as secret_eval:
            out = json.loads(browser_vault_fill("bw:abc", task_id="t"))
            out.pop("next")
            assert out == {"success": True, "filled_fields": 1, "backend": "bitwarden", "kind": "login",
                           "origin": "https://example.com", "identifier_filled": False}
            assert prompts == [("bitwarden", "Bitwarden")]
            # Now unlocked: listing exposes metadata only, never the password.
            listed = json.loads(browser_vault_list())
            assert listed["items"][0]["handle"] == "bw:abc"
            assert listed["items"][0]["identifier"] == "jane@example.com"
            assert "plain sentence nobody would flag 7" not in json.dumps(listed)
            # The password reached the fill script (and its read-back), never a listing.
            assert "plain sentence nobody would flag 7" in secret_eval.call_args_list[0].args[1]
    finally:
        unlock_mod.set_unlock_prompt_callback(None)

    calls = [json.loads(line) for line in log.read_text(encoding="utf-8-sig").splitlines()]
    unlock_calls = [c for c in calls if c["argv"][:2] == ["unlock", "--raw"]]
    assert len(unlock_calls) == 1 and unlock_calls[0]["pw"] == "correct horse" and unlock_calls[0]["stdin"] == ""
    assert all("correct horse" not in " ".join(c["argv"]) for c in calls), "master password must never be argv"
    assert all(c["BW_SESSION"] == "SESSION-TOKEN-123" for c in calls if c["argv"][0] != "unlock")
    assert "HERMES_BW_MASTER" not in os.environ, "master password env var is child-only"

    # Tokens are profile-scoped: another HERMES_HOME sees the manager locked and cannot lock ours.
    other = str(exe.parent / "other-profile")
    with patch.dict(os.environ, {"HERMES_HOME": other}):
        assert not backend.is_unlocked()
        unlock_mod.lock("bitwarden")
    assert backend.is_unlocked()

    unlock_mod.lock("bitwarden")
    assert not backend.is_unlocked()
    assert os.environ.get("BW_SESSION") is None, "session token must never touch the process env"


def test_lock_during_unlock_wins_and_only_the_owning_session_release_drops_a_token(fake_bw, monkeypatch):
    """A Lock acknowledged while `bw unlock` is still running must not be undone when the child returns;
    a session teardown releases only the tokens that session unlocked."""
    exe, _log = fake_bw
    patcher, backend = _enabled(exe)
    with patcher:
        # Lock races the in-flight unlock: the generation moved, so the late token is discarded.
        gen = unlock_mod.begin_unlock("bitwarden")
        unlock_mod.lock("bitwarden")
        assert unlock_mod.store_session_token("bitwarden", "LATE-TOKEN", gen) is False
        assert not backend.is_unlocked()

        unlock_mod.set_current_session_id("sess-A")
        backend.unlock("correct horse")
        assert backend.is_unlocked()
        unlock_mod.release_session("sess-B")  # an unrelated sibling session ends
        assert backend.is_unlocked()
        unlock_mod.release_session("sess-A")
        assert not backend.is_unlocked()
        unlock_mod.set_current_session_id(None)


def test_bitwarden_multi_uri_item_binds_every_saved_web_origin():
    """A Bitwarden login with several URIs binds all of them (deduped, first stays
    primary); non-web URIs and URIs marked match=Never (5) never widen the fill set."""
    backend = BitwardenLoginBackend({"enabled": True})
    items_json = json.dumps([{
        "id": "multi", "type": 1, "name": "Amazon", "creationDate": "2026-01-01T00:00:00Z",
        "login": {"username": "jane@example.com", "uris": [
            {"uri": "https://amazon.co.uk/signin"},
            {"uri": "https://www.amazon.co.uk"},
            {"uri": "https://eu.account.amazon.com"},
            {"uri": "androidapp://com.amazon.shopping"},
            {"uri": "not a url"},
            {"uri": "https://never.amazon.co.uk", "match": 5},
        ]},
    }])
    with patch.object(backend, "_session", return_value=("test-session", False)), \
         patch.object(backend, "_bw", return_value="fake-bw"), \
         patch.object(backend, "_run", return_value=items_json):
        metas = backend.list_items()
    assert len(metas) == 1
    assert metas[0].origin == "https://amazon.co.uk"
    assert list(metas[0].allowed_origins) == ["https://amazon.co.uk", "https://www.amazon.co.uk",
                                              "https://eu.account.amazon.com"]


def test_onepassword_multi_url_item_binds_every_saved_web_origin():
    """A 1Password login with several websites binds all of them; the app URI is kept
    out of the fill set and a single-URL item is unchanged."""
    from agent.vault_backends.onepassword import OnePasswordLoginBackend, _all_origins, _web_origins

    backend = OnePasswordLoginBackend({"enabled": True})
    items_json = json.dumps([{
        "id": "multi", "title": "Amazon", "created_at": "2026-01-01T00:00:00Z",
        "additional_information": "jane@example.com",
        "urls": [{"href": "https://amazon.co.uk"}, {"href": "https://www.amazon.co.uk"},
                 {"href": "https://eu.account.amazon.com"}, {"href": "androidapp://com.amazon.shopping"},
                 {"href": "::not parseable::"}],
    }, {
        "id": "single", "title": "Shop", "created_at": "2026-01-01T00:00:00Z",
        "urls": [{"href": "https://shop.example.com"}],
    }])
    with patch.object(OnePasswordLoginBackend, "is_unlocked", return_value=True), \
         patch.object(backend, "_run", return_value=items_json):
        metas = {m.id: m for m in backend.list_items()}
    assert metas["op:multi"].origin == "https://amazon.co.uk"
    assert list(metas["op:multi"].allowed_origins) == ["https://amazon.co.uk", "https://www.amazon.co.uk",
                                                       "https://eu.account.amazon.com"]
    assert metas["op:single"].origin == "https://shop.example.com"
    assert list(metas["op:single"].allowed_origins) == ["https://shop.example.com"]
    # helpers: dedupe keeps first occurrence; app-only items keep their single origin
    assert _all_origins(["https://a.com/x", "https://a.com/y"]) == ["https://a.com"]
    assert _web_origins(["androidapp://com.x"]) == ("androidapp://com.x",)


def test_ambient_bw_file_and_fresh_metadata(fake_bw):
    exe, log = fake_bw
    session = exe.parent / "session"
    backend = BitwardenLoginBackend({"binary_path": str(exe), "session_file": str(session)})
    assert not backend.is_unlocked()
    session.write_text("")
    session.chmod(0o600)
    assert not backend.is_unlocked()
    session.write_text("SESSION-TOKEN-123")
    session.chmod(0o644)
    assert not backend.is_unlocked()
    session.chmod(0o600)
    assert backend.is_unlocked()
    assert backend.list_items()[0].id == "bw:abc"
    assert backend.list_items()[0].id == "bw:abc"
    assert len(log.read_text().splitlines()) == 2
    session.write_text("invalid")
    with pytest.raises(RuntimeError, match="bw-bridge unlock"):
        backend.list_items()


def test_ambient_op_errors_do_not_prompt(monkeypatch):
    from types import SimpleNamespace
    from agent.vault_backends.onepassword import OnePasswordLoginBackend
    backend = OnePasswordLoginBackend({"ambient_auth": True, "display_name": "DeLoSecrets"})
    assert backend.is_unlocked() and backend.display_name == "DeLoSecrets"
    monkeypatch.setattr(backend, "_op", lambda: "op")
    monkeypatch.setattr("agent.vault_backends.onepassword.run_cli", lambda *a, **kw: SimpleNamespace(returncode=1, stderr="not signed in"))
    with pytest.raises(RuntimeError, match="not signed in"):
        backend.list_items()


def test_onepassword_backend_env_forwards_config_directory(monkeypatch):
    """Vault reads use the same explicit 1Password CLI config location."""
    from agent.vault_backends.onepassword import OnePasswordLoginBackend

    monkeypatch.setenv("OP_CONFIG_DIR", "/tmp/op-config")
    backend = OnePasswordLoginBackend({"enabled": True})

    assert backend._env(None)["OP_CONFIG_DIR"] == "/tmp/op-config"


# A stand-in `op` holding the real CLI's service-account rule: `item get` without a vault query exits 1
# with op's own message (op 2.32 checks this client-side, before it even decodes the token).
_FAKE_OP = r'''#!/usr/bin/env python3
import json, os, sys
argv = sys.argv[1:]
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "op.log"), "a") as log:
    log.write(json.dumps(argv) + "\n")
if argv[:2] == ["item", "list"]:
    print(json.dumps([{"id": i, "title": i, "vault": {"id": "vault-" + i[-1]},
                       "urls": [{"href": "https://example.com/login"}]} for i in ("item-a", "item-b", "item-c")])); sys.exit(0)
if argv[:2] == ["item", "get"]:
    if os.environ.get("OP_SERVICE_ACCOUNT_TOKEN") and "--vault" not in argv:
        sys.stderr.write("a vault query must be provided when this command is called by a service account\n"); sys.exit(1)
    if "item-c" in argv:  # a revoked/garbled token: op's own wording mentions a session
        sys.stderr.write("error initializing client: Validation: (failed to session.DecodeSACredentials)\n"); sys.exit(1)
    print("123456" if "--otp" in argv else "dummy-password"); sys.exit(0)
sys.exit(2)
'''


@pytest.fixture
def fake_op_service_account(tmp_path):
    from agent.vault_backends.onepassword import OnePasswordLoginBackend

    exe = tmp_path / "op"
    exe.write_text(_FAKE_OP, encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    token = lambda name, default="": "dummy-sa-token" if name == "OP_SERVICE_ACCOUNT_TOKEN" else default
    with patch("agent.secret_scope.get_secret", side_effect=token):
        # a fresh backend per tool call, exactly as backend_for_handle builds one: nothing listed yet
        yield (lambda: OnePasswordLoginBackend({"binary_path": str(exe)})), tmp_path / "op.log"


def test_onepassword_service_account_reads_name_the_items_own_vault(fake_op_service_account):
    """#108335: a service account can list logins but every fill/OTP read failed because
    `op item get` never named a vault. Each read now carries the vault its listing reported."""
    new_backend, log = fake_op_service_account
    fill = new_backend()  # a fill: get_meta proves handle + origin, then the read reuses that listing
    assert fill.get_meta("op:item-b") is not None
    assert fill.resolve_password("op:item-b") == "dummy-password"
    assert new_backend().resolve_otp("op:item-a") == "123456"  # a code read on a fresh backend lists once
    calls = [a[:2] if a[:2] == ["item", "list"] else a for a in map(json.loads, log.read_text(encoding="utf-8-sig").splitlines())]
    assert calls == [["item", "list"], ["item", "get", "item-b", "--vault", "vault-b", "--fields", "label=password", "--reveal"],
                     ["item", "list"], ["item", "get", "item-a", "--vault", "vault-a", "--otp"]]


def test_onepassword_service_account_refusals_name_the_real_cause(fake_op_service_account):
    """A handle no listing returned is refused before any secret read, and a token op rejects
    surfaces op's error rather than an unlock prompt a service account can never satisfy."""
    new_backend, log = fake_op_service_account
    with pytest.raises(RuntimeError, match="not found"):
        new_backend().resolve_password("op:--help")
    assert new_backend().resolve_otp("op:ghost") is None
    assert all(json.loads(a)[:2] != ["item", "get"] for a in log.read_text(encoding="utf-8-sig").splitlines())
    with pytest.raises(RuntimeError, match="DecodeSACredentials"):
        new_backend().resolve_password("op:item-c")


def test_headless_list_and_fill_resolve_through_an_ambient_session_file(fake_bw, monkeypatch):
    """The fleet incident (2026-12-10): a gateway session cannot prompt, so an external manager was
    locked forever. A bw-bridge session file makes it usable headless, through the real handlers."""
    exe, log = fake_bw
    from tools.browser_vault_tool import browser_vault_list

    session = exe.parent / "session"
    backend = BitwardenLoginBackend({"enabled": True, "binary_path": str(exe), "session_file": str(session)})
    monkeypatch.setenv("HERMES_CRON_SESSION", "1")  # headless
    with patch("agent.vault_backends.base.enabled_backends", return_value=[backend]), \
         patch("agent.vault_backends.enabled_backends", return_value=[backend]):
        locked = json.loads(browser_vault_list())
        assert locked["items"] == []
        assert locked["locked"][0]["unlock"] == "unavailable_in_this_session"
        assert "bw-bridge unlock" in locked["locked"][0]["reason"]

        session.write_text("SESSION-TOKEN-123\n")
        session.chmod(0o600)
        listed = json.loads(browser_vault_list())
        assert "locked" not in listed
        assert [i["handle"] for i in listed["items"]] == ["bw:abc"]
        assert json.loads(browser_vault_list(site="EXAMPLE.com"))["items"][0]["handle"] == "bw:abc"
        assert json.loads(browser_vault_list(site="nowhere"))["items"] == []
        assert backend.resolve_password("bw:abc") == "plain sentence nobody would flag 7"
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    assert all(r["BW_SESSION"] == "SESSION-TOKEN-123" for r in rows)
    assert all("SESSION-TOKEN-123" not in " ".join(r["argv"]) for r in rows)
    assert "BW_SESSION" not in os.environ
    assert not unlock_mod.is_unlocked("bitwarden"), "an ambient session is never cached in process memory"


def test_unfiltered_list_caps_at_40_and_says_how_many_were_omitted(monkeypatch):
    from agent.vault_store import VaultItemMeta
    from tools.browser_vault_tool import browser_vault_list

    class Many:
        name, display_name, needs_unlock = "onepassword", "DeLoSecrets", True
        def is_unlocked(self): return True
        def list_items(self):
            return [VaultItemMeta(id=f"op:{n}", kind="login", label=f"Site {n}", origin=f"https://s{n}.example",
                                  created_at="", allowed_origins=(f"https://s{n}.example",)) for n in range(55)]

    with patch("agent.vault_backends.enabled_backends", return_value=[Many()]):
        out = json.loads(browser_vault_list())
        assert len(out["items"]) == 40 and out["truncated"] == 15 and "site=" in out["hint"]
        narrowed = json.loads(browser_vault_list(site="s54.example"))
        assert [i["handle"] for i in narrowed["items"]] == ["op:54"] and "truncated" not in narrowed


def test_ambient_op_lists_and_resolves_headless_with_no_token(tmp_path, monkeypatch):
    """op-router authenticates itself: no service-account token, no session, no prompt."""
    from agent.vault_backends.onepassword import OnePasswordLoginBackend
    from tools.browser_vault_tool import browser_vault_list

    op = tmp_path / "op"
    op.write_text(r'''#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
assert not any(k.startswith(("OP_SESSION", "OP_SERVICE_ACCOUNT_TOKEN")) for k in os.environ), "ambient op got a token"
if a[:2] == ["item", "list"]:
    print(json.dumps([{"id": "ksj", "title": "AutomaticAI-Portal-Admin", "vault": {"id": "v1"},
                       "additional_information": "jarad@example.com", "urls": [{"href": "https://automaticai.io"}]}])); sys.exit(0)
if a[:2] == ["item", "get"] and "--reveal" in a:
    assert a[2:5] == ["ksj", "--vault", "v1"], a
    print("pw-value"); sys.exit(0)
sys.exit(2)
''', encoding="utf-8")
    op.chmod(0o700)
    monkeypatch.setenv("HERMES_CRON_SESSION", "1")
    monkeypatch.delenv("OP_SERVICE_ACCOUNT_TOKEN", raising=False)
    backend = OnePasswordLoginBackend({"enabled": True, "binary_path": str(op), "ambient_auth": True,
                                       "display_name": "DeLoSecrets"})
    with patch("agent.vault_backends.enabled_backends", return_value=[backend]):
        out = json.loads(browser_vault_list(site="automaticai"))
    assert "locked" not in out and out["items"][0]["handle"] == "op:ksj"
    assert backend.resolve_password("op:ksj") == "pw-value"
