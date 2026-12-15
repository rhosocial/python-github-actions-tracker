# tests/integration/test_keycloak_web_session.py
"""Opt-in: a real Keycloak token in the browser cookie resolves a Principal.

The login itself belongs to the user-facing application (python-user): it runs
the authorization-code + PKCE flow and sets the session cookie. This check
covers the tracker's half -- reading that cookie and verifying the JWT locally
against the realm's JWKS, with no call to the issuer on the request path.

Enable with::

    AP_KEYCLOAK_E2E=1 \
    GHAT_OAUTH_ISSUER=https://<auth-domain>/realms/rhosocial \
    GHAT_OAUTH_AUDIENCE=ghat \
    GHAT_E2E_SESSION_JWT=<access token from the user-app login> \
    pytest tests/integration/test_keycloak_web_session.py

CI does not set these, so the module is skipped there.
"""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest
from rhosocial.agentplane.security.keycloak import AsyncKeycloakResolver, KeycloakConfig

from rhosocial.github_actions_tracker.adapters.web.session import WebSessionIdentity

pytestmark = pytest.mark.skipif(
    os.environ.get("AP_KEYCLOAK_E2E") != "1",
    reason="set AP_KEYCLOAK_E2E=1 (and the GHAT_OAUTH_* / session token) to run",
)


async def test_the_session_cookie_verifies_against_the_realm_jwks() -> None:
    issuer = os.environ.get("GHAT_OAUTH_ISSUER", "")
    audience = os.environ.get("GHAT_OAUTH_AUDIENCE", "")
    token = os.environ.get("GHAT_E2E_SESSION_JWT", "")
    if not issuer or not audience or not token:
        pytest.skip("GHAT_OAUTH_ISSUER, GHAT_OAUTH_AUDIENCE and GHAT_E2E_SESSION_JWT are required")

    resolver = AsyncKeycloakResolver(KeycloakConfig(issuer=issuer, audience=audience))
    identity = WebSessionIdentity(resolver, cookie_name="RHOSOCIAL_ACCESS")
    request = SimpleNamespace(
        headers={},
        cookies={"RHOSOCIAL_ACCESS": token},
    )
    try:
        principal = await identity(request)
    finally:
        await resolver.aclose()

    assert principal is not None
    assert principal.subject
    assert principal.claims.get("iss") == issuer
