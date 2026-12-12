# tests/adapters/test_agentplane_scopes.py
"""A1.3 slice 3: the legacy -> agentplane scope translation.

The target vocabulary is declared once per tool; the legacy mapping is derived
from it plus the existing ``TOOL_SCOPES``, so a new tool cannot be added to one
table and forgotten in the other.
"""

from __future__ import annotations

import asyncio

import pytest
from rhosocial.agentplane import validate_scope

from rhosocial.github_actions_tracker.adapters.mcp.auth import StaticBearerCredentialSource
from rhosocial.github_actions_tracker.adapters.mcp.scopes import SCOPES, TOOL_SCOPES
from rhosocial.github_actions_tracker.agentplane_scopes import (
    ADMIN_SCOPE,
    AGENTPLANE_SCOPES,
    AGENTPLANE_TOOL_SCOPES,
    LEGACY_TO_AGENTPLANE,
    MappedScopeTokenVerifier,
    map_scopes,
)


def test_every_tool_has_a_valid_target_scope() -> None:
    assert set(AGENTPLANE_TOOL_SCOPES) == set(TOOL_SCOPES)
    for scope in AGENTPLANE_SCOPES:
        assert validate_scope(scope) == scope


def test_legacy_read_expands_to_all_read_resources() -> None:
    assert LEGACY_TO_AGENTPLANE["ghat:read"] == frozenset(
        {
            "ghat.status:read",
            "ghat.repos:read",
            "ghat.runs:read",
            "ghat.jobs:read",
            "ghat.logs:read",
        }
    )


def test_legacy_write_and_admin() -> None:
    assert LEGACY_TO_AGENTPLANE["ghat:write"] == frozenset({"ghat.runs:write"})
    assert LEGACY_TO_AGENTPLANE["ghat:admin"] == frozenset({ADMIN_SCOPE})


def test_mapping_keeps_target_scopes_and_drops_unknown() -> None:
    assert map_scopes(["ghat.runs:read"]) == frozenset({"ghat.runs:read"})
    assert map_scopes(["unknown", "ghat:read"]) == LEGACY_TO_AGENTPLANE["ghat:read"]
    assert map_scopes([]) == frozenset()


def test_every_legacy_scope_of_the_service_is_mapped() -> None:
    assert set(SCOPES) <= set(LEGACY_TO_AGENTPLANE)


def test_verifier_rewrites_scopes_and_preserves_the_rest() -> None:
    source = StaticBearerCredentialSource("key", ["ghat:read"])
    access = asyncio.run(MappedScopeTokenVerifier(source).verify_token("key"))
    assert access is not None
    assert access.subject == "operator"
    assert set(access.scopes) == set(LEGACY_TO_AGENTPLANE["ghat:read"])


def test_verifier_returns_none_for_a_bad_key() -> None:
    source = StaticBearerCredentialSource("key", ["ghat:read"])
    assert asyncio.run(MappedScopeTokenVerifier(source).verify_token("wrong")) is None


def test_tables_cannot_drift(monkeypatch) -> None:
    from rhosocial.github_actions_tracker import agentplane_scopes

    monkeypatch.setitem(agentplane_scopes.TOOL_SCOPES, "extra_tool", "ghat:read")
    with pytest.raises(RuntimeError):
        agentplane_scopes._derive_legacy_mapping()
