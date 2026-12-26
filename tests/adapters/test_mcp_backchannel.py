# tests/adapters/test_mcp_backchannel.py
"""The MCP transport switch: what it changes, and what it must leave alone.

``create_mcp_app`` has three authentication shapes and one switch. The switch
must reach the library on the authenticated paths, reach the hand-assembled
development transport on the anonymous one, and change nothing when it is off --
the default deployment still serves the stateless 2026-07-28 transport.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
import rhosocial.agentplane.security as security
import rhosocial.agentplane.shell.mcp as mcp_shell
from mcp.server import MCPServer
from rhosocial.agentplane.errors import ConfigurationError

from rhosocial.github_actions_tracker.adapters.mcp import server as mcp_server
from rhosocial.github_actions_tracker.adapters.mcp.scopes import SCOPES, TOOL_SCOPES

# These cases assemble the standalone identity, which is an optional library.
# Without it a local deployment refuses to serve (correctly), and the transport
# flags cannot be observed here; the module runs wherever the extra is installed.
pytest.importorskip("rhosocial.user")


class _Inner:
    """A stand-in for the ASGI app the library returns."""


@pytest.fixture(autouse=True)
def _anonymous_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "GHAT_OAUTH_ISSUER",
        "GHAT_RESOURCE_URL",
        "GHAT_IDENTITY_SYSTEM",
        "GHAT_IDENTITY_OAUTH_ISSUER",
        "GHAT_IDENTITY_OAUTH_AUDIENCE",
        "GHAT_IDENTITY_OAUTH_JWKS_URI",
        "GHAT_IDENTITY_RESOURCE",
        "GHAT_PUBLIC_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    # The switch tests do not present a token; they only need the deployment to
    # be a local one, which is now the only unauthenticated-by-configuration
    # mode the app cannot start without.
    monkeypatch.setenv("GHAT_IDENTITY_SYSTEM", "local")
    monkeypatch.setenv("RHOSOCIAL_GHAT_LOCAL_SESSION_SECRET", "backchannel-test-secret")


def _capture_build(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Record what ``create_mcp_app`` hands the library's builder."""
    captured: dict[str, Any] = {}

    def fake_build(server: Any, **kwargs: Any) -> _Inner:
        captured.update(kwargs)
        return _Inner()

    monkeypatch.setattr(mcp_shell, "build_mcp_app", fake_build)
    return captured


def test_the_switch_reaches_the_library(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GHAT_IDENTITY_SYSTEM", "local")
    captured = _capture_build(monkeypatch)

    mcp_server.create_mcp_app(backchannel=True, session_idle_timeout=900.0)

    assert captured["backchannel"] is True
    assert captured["session_idle_timeout"] == 900.0
    # The library owns the session cap when the caller names none.
    assert "max_sessions" not in captured
    # The switch selects the transport; it does not add a protocol gate, and
    # the library refuses that combination rather than letting it through.
    assert "enforce_protocol_revision" not in captured
    assert captured.get("json_response") is not True


def test_the_default_call_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GHAT_IDENTITY_SYSTEM", "local")
    captured = _capture_build(monkeypatch)

    mcp_server.create_mcp_app(backchannel=False)

    assert "backchannel" not in captured
    assert "session_idle_timeout" not in captured
    assert "max_sessions" not in captured


def test_an_explicit_session_cap_is_passed_through(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GHAT_IDENTITY_SYSTEM", "local")
    captured = _capture_build(monkeypatch)

    mcp_server.create_mcp_app(backchannel=True, session_idle_timeout=900.0, max_sessions=25)

    assert captured["max_sessions"] == 25


def test_the_switch_defaults_to_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    """``backchannel=None`` is the production path: the environment decides."""
    from rhosocial.github_actions_tracker.config import get_settings

    monkeypatch.setenv("GHAT_MCP_BACKCHANNEL", "1")
    get_settings.cache_clear()
    try:
        captured = _capture_build(monkeypatch)
        mcp_server.create_mcp_app()
    finally:
        get_settings.cache_clear()

    assert captured["backchannel"] is True


def test_an_ignored_switch_is_called_out(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """On without a delegated store means no tool can use the session."""
    monkeypatch.setattr(MCPServer, "streamable_http_app", lambda self, **kwargs: _Inner())

    with caplog.at_level("WARNING"):
        mcp_server.create_mcp_app(backchannel=True, session_idle_timeout=None, task_store=None)

    assert any("no task store is configured" in record.message for record in caplog.records)


def test_the_library_refuses_the_gate_this_mode_cannot_live_with() -> None:
    """A deployment mistake is a configuration error, not a silent downgrade.

    ``create_mcp_app`` never passes ``enforce_protocol_revision``; if a future
    caller of the library ever adds both, the library must refuse rather than
    serve a transport whose handshake its own gate answers 400 to.
    """
    resource = "https://tracker.example.com/mcp"
    server = mcp_server.create_mcp_server(
        auth=mcp_shell.auth_settings("https://auth.example/realms/main", resource),
        token_verifier=object(),
    )
    config = security.ServiceConfig(resource=resource, scopes=SCOPES, tool_scopes=TOOL_SCOPES)

    with pytest.raises(ConfigurationError):
        mcp_shell.build_mcp_app(
            server,
            config=config,
            verifier=object(),
            backchannel=True,
            enforce_protocol_revision=True,
        )


def test_a_session_budget_shorter_than_a_wait_is_called_out(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A session that dies mid-wait takes the back channel with it."""
    monkeypatch.setattr(MCPServer, "streamable_http_app", lambda self, **kwargs: _Inner())
    store = SimpleNamespace()

    with caplog.at_level("WARNING"):
        mcp_server.create_mcp_app(backchannel=True, session_idle_timeout=1.0, task_store=store)

    assert any("does not outlast" in record.message for record in caplog.records)


def test_a_long_enough_session_budget_is_quiet(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(MCPServer, "streamable_http_app", lambda self, **kwargs: _Inner())
    store = SimpleNamespace()

    with caplog.at_level("WARNING"):
        mcp_server.create_mcp_app(backchannel=True, session_idle_timeout=3600.0, task_store=store)

    assert not [record for record in caplog.records if "outlast" in record.message]
