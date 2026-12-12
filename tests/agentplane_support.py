# tests/adapters/agentplane_support.py
"""Shared fakes for the agentplane migration slices.

One complete fake container, so adding a route group to ``build_rest_application``
does not force every older test to grow another attribute.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

API_KEY = "test-api-key"


class AcceptingAuthorization:
    """The tracker's static-key check, accepting exactly ``API_KEY``."""

    def verify_bearer(self, token: str) -> bool:
        return token == API_KEY


def fake_rest_container(**overrides: Any) -> SimpleNamespace:
    """A container with every service the migrated REST app binds.

    Overrides replace individual attributes, so a test names only what it fakes.
    """
    services: dict[str, Any] = {
        "query": SimpleNamespace(),
        "workflow": SimpleNamespace(),
        "token": SimpleNamespace(),
        "repository": SimpleNamespace(),
        "trigger": SimpleNamespace(),
        "authorization": AcceptingAuthorization(),
    }
    services.update(overrides)
    return SimpleNamespace(**services)


def _with_operator(fn: Any) -> Any:
    """Run a migrated tool as the operator, the way the MCP transport would."""

    async def wrapped(**kwargs: Any) -> Any:
        from mcp.server.auth.middleware.auth_context import auth_context_var
        from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
        from mcp.server.auth.provider import AccessToken

        from rhosocial.github_actions_tracker.agentplane_scopes import AGENTPLANE_SCOPES

        access = AccessToken(
            token="test-token",
            client_id="test-client",
            scopes=sorted(AGENTPLANE_SCOPES),
            subject="operator",
        )
        marker = auth_context_var.set(AuthenticatedUser(access))
        try:
            return await fn(**kwargs)
        finally:
            auth_context_var.reset(marker)

    return wrapped


def register_tools(recorder: Any, container: Any) -> None:
    """Register every migrated MCP tool on a recorder (test-only bridge).

    The production registration is ``build_application(container).mount_mcp``;
    tests keep their recorder pattern by replaying the same registration, with
    an operator identity so the access Feature behaves as it does in service.
    """
    from mcp.server import MCPServer

    from rhosocial.github_actions_tracker.agentplane_app import build_application

    server = MCPServer("test")
    build_application(container).mount_mcp(server)
    for tool in server._tool_manager.list_tools():
        recorder.tool(name=tool.name)(_with_operator(tool.fn))


__all__ = ["API_KEY", "AcceptingAuthorization", "fake_rest_container", "register_tools"]
