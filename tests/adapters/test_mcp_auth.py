# tests/adapters/test_mcp_auth.py
"""Static bearer wiring for the MCP adapter.

The key is the credential ``local`` mode uses, so these tests pin three things:
the comparison accepts exactly one string, the SDK sees the scopes the ASGI
layers check, and the app chooses the authenticated stack only when a key is
configured (the canonical ``agentplane`` block is covered by
``tests/app/test_identity_settings.py``).
"""

from __future__ import annotations

import asyncio

import pytest
from rhosocial.agentplane.security import SELF_ISSUED
from rhosocial.agentplane.shell.mcp import ResourceEndpoints

from rhosocial.github_actions_tracker.adapters.mcp.auth import (
    STATIC_SUBJECT,
    StaticBearerCredentialSource,
)
from rhosocial.github_actions_tracker.adapters.mcp.scopes import SCOPES
from rhosocial.github_actions_tracker.adapters.mcp.server import create_mcp_app

KEY = "sm_test_key"

#: Every name the identity block reads -- canonical and deprecated. Clearing
#: them makes each test's own environment the only input, so an ambient export
#: of the console block cannot put the process into OAuth mode behind its back.
IDENTITY_NAMES = (
    "GHAT_IDENTITY_SYSTEM",
    "GHAT_IDENTITY_OAUTH_ISSUER",
    "GHAT_IDENTITY_OAUTH_AUDIENCE",
    "GHAT_IDENTITY_OAUTH_JWKS_URI",
    "GHAT_IDENTITY_RESOURCE",
    "GHAT_PUBLIC_URL",
    "GHAT_OAUTH_ISSUER",
    "GHAT_OAUTH_AUDIENCE",
    "GHAT_RESOURCE_URL",
    "GHAT_PUBLIC_BASE_URL",
)


@pytest.fixture(autouse=True)
def _no_ambient_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in IDENTITY_NAMES:
        monkeypatch.delenv(name, raising=False)


def _layers(app: object) -> list[object]:
    """Every wrapper between the ASGI entry point and the SDK app.

    ``create_mcp_app`` returns the database-bound wrapper, so the auth stack is
    no longer the outermost object; walk ``_app`` the way the wrappers chain.
    """
    layers: list[object] = []
    current = app
    while current is not None and current not in layers:
        layers.append(current)
        current = getattr(current, "_app", None)
    return layers


def test_accepts_only_the_configured_key() -> None:
    """One exact string is the operator; everything else is anonymous."""
    source = StaticBearerCredentialSource(KEY, SCOPES)

    principal = asyncio.run(source.verify(KEY))
    assert principal is not None
    assert principal.central_user_id == STATIC_SUBJECT
    assert principal.client_id == SELF_ISSUED
    assert principal.scopes == frozenset(SCOPES)

    assert asyncio.run(source.verify("sm_other")) is None
    assert asyncio.run(source.verify("")) is None
    # A non-ASCII token must be refused rather than raising: compare_digest on
    # str operands rejects non-ASCII instead of returning False.
    assert asyncio.run(source.verify("密钥")) is None
    assert source.metadata() is None


def test_sdk_token_carries_the_scopes() -> None:
    """The SDK's AccessToken is what its BearerAuthBackend checks."""
    source = StaticBearerCredentialSource(KEY, SCOPES)

    token = asyncio.run(source.verify_token(KEY))
    assert token is not None
    assert token.subject == STATIC_SUBJECT
    assert token.client_id == SELF_ISSUED
    assert token.scopes == sorted(SCOPES)
    assert asyncio.run(source.verify_token("sm_other")) is None


def test_api_key_selects_the_authenticated_stack(monkeypatch) -> None:
    """A configured key must produce the ASGI layers, not the bare SDK app."""
    monkeypatch.setenv("GHAT_API_KEY", KEY)

    assert any(isinstance(layer, ResourceEndpoints) for layer in _layers(create_mcp_app()))


def test_without_credentials_the_development_fallback_stays(monkeypatch) -> None:
    """No key and no issuer is the unauthenticated local-only mode."""
    monkeypatch.delenv("GHAT_API_KEY", raising=False)

    assert not any(isinstance(layer, ResourceEndpoints) for layer in _layers(create_mcp_app()))
