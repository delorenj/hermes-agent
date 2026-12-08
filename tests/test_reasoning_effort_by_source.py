"""``agent.reasoning_effort_by_source``: only the sources a person waits on run the high level; and the
call's resolved effort beats a provider ``extra_body.reasoning_effort`` on the wire."""

from __future__ import annotations

import pytest

from hermes_constants import resolve_reasoning_config, resolve_source_reasoning_effort

POLICY = {
    "reasoning_effort": "high",
    "reasoning_effort_by_source": {"telegram": "xhigh", "CLI": "xhigh", "oneshot": "high", "cron": "medium"},
}


def _cfg(**agent):
    return {"model": {"default": "m"}, "agent": {**POLICY, **agent}}


def test_interactive_source_gets_its_level():
    assert resolve_reasoning_config(_cfg(), "m", source="telegram") == {"enabled": True, "effort": "xhigh"}
    assert resolve_reasoning_config(_cfg(), "m", source="cli") == {"enabled": True, "effort": "xhigh"}  # case-insensitive key


def test_unlisted_source_falls_to_global():
    assert resolve_reasoning_config(_cfg(), "m", source="bloodbank") == {"enabled": True, "effort": "high"}
    assert resolve_reasoning_config(_cfg(), "m", source="subagent") == {"enabled": True, "effort": "high"}


def test_no_source_keeps_legacy_resolution():
    assert resolve_reasoning_config(_cfg(), "m") == {"enabled": True, "effort": "high"}
    assert resolve_reasoning_config({"agent": {"reasoning_effort": "low"}}, "m", source="telegram") == {
        "enabled": True, "effort": "low"}


def test_source_beats_per_model_override():
    cfg = _cfg(reasoning_overrides={"m": "max"})
    assert resolve_reasoning_config(cfg, "m", source="cron") == {"enabled": True, "effort": "medium"}
    assert resolve_reasoning_config(cfg, "m", source="bloodbank") == {"enabled": True, "effort": "max"}


def test_source_can_disable_thinking_and_bad_value_falls_through():
    cfg = _cfg(reasoning_effort_by_source={"cron": False, "oneshot": "turbo"})
    assert resolve_reasoning_config(cfg, "m", source="cron") == {"enabled": False}
    assert resolve_reasoning_config(cfg, "m", source="oneshot") == {"enabled": True, "effort": "high"}


@pytest.mark.parametrize("table", [None, "x", [], {}])
def test_malformed_table_is_ignored(table):
    assert resolve_source_reasoning_effort({"reasoning_effort_by_source": table}, "cli") is None
    assert resolve_source_reasoning_effort(None, "cli") is None
    assert resolve_source_reasoning_effort({"reasoning_effort_by_source": {"cli": "low"}}, None) is None


def test_agent_source_label(monkeypatch):
    from types import SimpleNamespace
    from agent.session_source import cli_reasoning_source, reasoning_source_for

    for var in ("HERMES_SESSION_SOURCE", "HERMES_SINGLE_QUERY_SESSION", "HERMES_SESSION_SOURCE_EXPLICIT"):
        monkeypatch.delenv(var, raising=False)
    assert reasoning_source_for(SimpleNamespace(platform="subagent")) == "subagent"
    assert reasoning_source_for(SimpleNamespace(platform="bloodbank")) == "bloodbank"
    assert reasoning_source_for(SimpleNamespace(platform=None)) == ""
    assert reasoning_source_for(SimpleNamespace()) == ""
    assert cli_reasoning_source() == "cli"


def test_delegation_child_uses_subagent_source_when_no_delegation_effort(monkeypatch):
    from types import SimpleNamespace
    import hermes_cli.config as hc
    from tools.delegate_tool_config import _child_reasoning

    monkeypatch.setattr(hc, "load_config", lambda: {"agent": {"reasoning_effort_by_source": {"subagent": "medium"}}})
    parent = SimpleNamespace(reasoning_config={"enabled": True, "effort": "xhigh"})
    # An explicit delegation.reasoning_effort still wins.
    assert _child_reasoning(parent, {"reasoning_effort": "low"}, None) == {"enabled": True, "effort": "low"}
    # None set: the subagent source level, not the parent's xhigh.
    assert _child_reasoning(parent, {}, None) == {"enabled": True, "effort": "medium"}
    # No policy: inherits the parent as before.
    monkeypatch.setattr(hc, "load_config", lambda: {"agent": {}})
    assert _child_reasoning(parent, {}, None) == {"enabled": True, "effort": "xhigh"}


class TestCallEffortBeatsProviderExtraBody:
    @pytest.fixture
    def transport(self):
        from agent.transports import get_transport
        return get_transport("chat_completions")

    def _build(self, transport, reasoning_config, *, profile=None, extra=None):
        kw = dict(
            model="automaticai/auto", messages=[{"role": "user", "content": "hi"}], tools=None,
            reasoning_config=reasoning_config, base_url="https://gw.example/v1",
            request_overrides={"extra_body": extra if extra is not None else {"reasoning_effort": "xhigh"}},
        )
        if profile is not None:
            kw["provider_profile"] = profile
        else:
            kw.update(model_lower="automaticai/auto", provider_name="automaticai")
        return transport.build_kwargs(**kw)

    @pytest.mark.parametrize("use_profile", [False, True])
    def test_call_level_replaces_provider_level(self, transport, use_profile):
        from providers import get_provider_profile
        profile = get_provider_profile("custom") if use_profile else None
        out = self._build(transport, {"enabled": True, "effort": "high"}, profile=profile)
        assert out["extra_body"]["reasoning_effort"] == "high"

    @pytest.mark.parametrize("use_profile", [False, True])
    def test_no_call_level_keeps_provider_default(self, transport, use_profile):
        from providers import get_provider_profile
        profile = get_provider_profile("custom") if use_profile else None
        out = self._build(transport, None, profile=profile)
        assert out["extra_body"]["reasoning_effort"] == "xhigh"

    def test_disabled_thinking_goes_out_as_none(self, transport):
        out = self._build(transport, {"enabled": False})
        assert out["extra_body"]["reasoning_effort"] == "none"

    def test_other_extra_body_keys_untouched_and_absent_key_not_added(self, transport):
        out = self._build(transport, {"enabled": True, "effort": "low"}, extra={"user": "u1", "reasoning_effort": "xhigh"})
        assert out["extra_body"] == {"user": "u1", "reasoning_effort": "low"}
        out = self._build(transport, {"enabled": True, "effort": "low"}, extra={"user": "u1"})
        assert "reasoning_effort" not in out["extra_body"]
