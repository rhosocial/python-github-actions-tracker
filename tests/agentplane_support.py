# tests/agentplane_support.py
"""Shared fakes for the agentplane migration slices.

One complete fake container, so adding a route group to ``build_rest_application``
does not force every older test to grow another attribute.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from rhosocial.agentplane import Principal

from rhosocial.github_actions_tracker.adapters.mcp.scopes import SCOPES
from rhosocial.github_actions_tracker.authorization.local import LOCAL_ISSUER

#: The one opaque local token the slice tests present.
LOCAL_TOKEN = "test-local-token"


class AcceptingLocalIdentity:
    """The standalone identity, accepting exactly ``LOCAL_TOKEN``.

    The slice tests exercise routing and projection, not the identity store; this
    double answers the same protocol the real facade does, with the deployment's
    whole scope vocabulary.
    """

    def __init__(self, token: str = LOCAL_TOKEN, subject: str = "1") -> None:
        self._token = token
        self._subject = subject

    async def verify(self, presented: str | None) -> Principal | None:
        if not presented or presented != self._token:
            return None
        return Principal(subject=self._subject, scopes=frozenset(SCOPES), issuer=LOCAL_ISSUER)

    async def verify_token(self, presented: str) -> Any:
        """The SDK-shaped view of :meth:`verify` (the MCP ``TokenVerifier``)."""
        from mcp.server.auth.provider import AccessToken

        principal = await self.verify(presented)
        if principal is None:
            return None
        return AccessToken(
            token=presented,
            client_id=principal.client_id,
            scopes=sorted(principal.scopes),
            expires_at=None,
            resource="",
            subject=principal.subject,
            claims={"iss": principal.issuer},
        )

    def metadata(self) -> None:
        """No authorization server: the PRM document is a 404."""
        return None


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
        "local_identity": AcceptingLocalIdentity(),
        # ``Container`` declares these three as optional, and ``None`` is its
        # answer when a given process has no database, no capture queue and no
        # capacity reader. Mirrored here so a tool that asks for them directly
        # reads a value instead of a missing attribute.
        "database": None,
        "capture_queue": None,
        "capacity": None,
    }
    services.update(overrides)
    return SimpleNamespace(**services)


def _with_principal(fn: Any) -> Any:
    """Run a migrated tool as a local user, the way the MCP transport would."""

    async def wrapped(**kwargs: Any) -> Any:
        from mcp.server.auth.middleware.auth_context import auth_context_var
        from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
        from mcp.server.auth.provider import AccessToken

        access = AccessToken(
            token=LOCAL_TOKEN,
            client_id="self",
            scopes=sorted(SCOPES),
            subject="1",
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
    a local principal so the access Feature behaves as it does in service.
    """
    from mcp.server import MCPServer

    from rhosocial.github_actions_tracker.agentplane_app import build_application

    server = MCPServer("test")
    build_application(container).mount_mcp(server)
    for tool in server._tool_manager.list_tools():
        recorder.tool(name=tool.name)(_with_principal(tool.fn))


__all__ = [
    "AcceptingLocalIdentity",
    "LOCAL_TOKEN",
    "fake_rest_container",
    "register_tools",
]
