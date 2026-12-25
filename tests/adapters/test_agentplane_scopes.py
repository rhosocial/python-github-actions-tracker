# tests/adapters/test_agentplane_scopes.py
"""One scope vocabulary, in the agentplane shape, shared by every surface."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from rhosocial.agentplane import Principal, validate_scope

from rhosocial.github_actions_tracker.adapters.mcp.descriptions import TOOL_DESCRIPTIONS
from rhosocial.github_actions_tracker.adapters.mcp.scopes import (
    ADMIN_SCOPE,
    SCOPES,
    TOOL_SCOPES,
    WEBHOOK_SCOPE,
)


def test_every_scope_is_agentplane_shaped() -> None:
    for scope in SCOPES:
        assert validate_scope(scope) == scope


def test_every_mcp_tool_has_a_scope() -> None:
    # The read tools are declared in TOOL_DESCRIPTIONS; the table also covers
    # the delegated-link tools, which are declared by their ActionSpecs.
    assert set(TOOL_DESCRIPTIONS) <= set(TOOL_SCOPES)


def test_tool_scopes_belong_to_the_vocabulary() -> None:
    assert set(TOOL_SCOPES.values()) <= set(SCOPES)
    assert ADMIN_SCOPE in SCOPES
    assert WEBHOOK_SCOPE in SCOPES


def test_a_local_token_is_projected_with_its_own_scopes() -> None:
    """The REST slice reads the token's scopes, not a blanket operator grant."""
    from rhosocial.github_actions_tracker.agentplane_app import LocalTokenResolver

    class _Local:
        async def verify(self, token: str) -> Principal | None:
            if token != "issued":
                return None
            return Principal(
                subject="7",
                scopes=frozenset({"ghat.runs:read"}),
                issuer="local",
            )

    resolver = LocalTokenResolver(_Local())
    principal = asyncio.run(resolver.resolve("issued"))

    assert principal is not None
    assert principal.subject == "7"
    assert principal.scopes == frozenset({"ghat.runs:read"})
    assert asyncio.run(resolver.resolve("other")) is None
    assert asyncio.run(resolver.resolve(None)) is None

    # The resolver renames nothing but the fields: a scope the token carries is
    # a scope the action check sees.
    assert principal.has_scope("ghat.runs:read")
    assert not principal.has_scope(ADMIN_SCOPE)
    assert SimpleNamespace(subject=principal.subject).subject == "7"
