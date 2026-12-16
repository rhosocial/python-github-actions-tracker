# tests/adapters/test_agentplane_scopes.py
"""One scope vocabulary, in the agentplane shape, shared by every surface."""

from __future__ import annotations

import asyncio

from rhosocial.agentplane import validate_scope

from rhosocial.github_actions_tracker.adapters.mcp.auth import StaticBearerCredentialSource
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


def test_the_static_source_carries_the_same_vocabulary() -> None:
    source = StaticBearerCredentialSource("key", SCOPES)
    access = asyncio.run(source.verify_token("key"))
    assert access is not None
    assert set(access.scopes) == set(SCOPES)
    assert asyncio.run(source.verify_token("wrong")) is None
