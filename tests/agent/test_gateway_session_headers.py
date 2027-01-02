"""Physical Hermes session attribution stays scoped to AutomaticAI requests."""

from contextvars import copy_context
from types import SimpleNamespace

from agent.portal_tags import (
    gateway_session_headers,
    reset_session_identity,
    set_session_identity,
    with_gateway_session_headers,
)


def test_physical_identity_is_scoped_and_restored():
    parent = set_session_identity("local-parent", "")
    try:
        child = set_session_identity("local-child", "local-parent")
        try:
            assert gateway_session_headers("https://api-direct.automaticai.io/v1") == {
                "X-Hermes-Session-Id": "local-child",
                "X-Hermes-Parent-Session-Id": "local-parent",
            }
            assert copy_context().run(gateway_session_headers, "https://api.automaticai.io/v1")["X-Hermes-Session-Id"] == "local-child"
        finally:
            reset_session_identity(child)
        assert gateway_session_headers("https://api.automaticai.io/v1") == {"X-Hermes-Session-Id": "local-parent"}
    finally:
        reset_session_identity(parent)
    assert gateway_session_headers("https://api.automaticai.io/v1") == {}


def test_auxiliary_headers_are_merged_only_for_gateway_hosts():
    token = set_session_identity("child", "parent")
    try:
        request = {"extra_headers": {"X-Other": "value"}}
        for url in ("https://evil.example/v1", "https://api.automaticai.io.evil.example/v1", "http://api.automaticai.io/v1"):
            assert with_gateway_session_headers(SimpleNamespace(base_url=url), request) == request
        actual = with_gateway_session_headers(SimpleNamespace(base_url="https://api.automaticai.io/v1"), request)
        assert actual["extra_headers"] == {"X-Other": "value", "X-Hermes-Session-Id": "child", "X-Hermes-Parent-Session-Id": "parent"}
        assert request == {"extra_headers": {"X-Other": "value"}}
    finally:
        reset_session_identity(token)
