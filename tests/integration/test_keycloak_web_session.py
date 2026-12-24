# tests/integration/test_keycloak_web_session.py
"""Opt-in: a real Keycloak token in the browser cookie resolves a Principal.

The login itself belongs to the user-facing application (python-user): it runs
the authorization-code + PKCE flow and sets the session cookie. This check
covers the tracker's half -- reading that cookie and verifying the JWT locally
against the realm's JWKS, with no call to the issuer on the request path. It
goes through the same seam ``serve web`` uses (``_web_identity``), which reads
the canonical identity block, so the check cannot pass against a second
construction site the deployment does not actually use.

Enable with::

    AP_KEYCLOAK_E2E=1 \
    GHAT_IDENTITY_SYSTEM=agentplane \
    GHAT_IDENTITY_OAUTH_ISSUER=https://<auth-domain>/realms/rhosocial \
    GHAT_IDENTITY_OAUTH_AUDIENCE=ghat \
    GHAT_PUBLIC_URL=https://<tracker-host> \
    GHAT_E2E_SESSION_JWT=<access token from the user-app login> \
    pytest tests/integration/test_keycloak_web_session.py

CI does not set these, so the module is skipped there.
"""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from rhosocial.github_actions_tracker.adapters.cli.commands.serve import _web_identity

pytestmark = pytest.mark.skipif(
    os.environ.get("AP_KEYCLOAK_E2E") != "1",
    reason="set AP_KEYCLOAK_E2E=1 (and the identity block / session token) to run",
)


async def test_the_session_cookie_verifies_against_the_realm_jwks() -> None:
    token = os.environ.get("GHAT_E2E_SESSION_JWT", "")
    if not token:
        pytest.skip("GHAT_E2E_SESSION_JWT is required")

    identity = _web_identity()
    if identity is None:
        pytest.skip("the canonical identity block does not select agentplane")

    request = SimpleNamespace(
        headers={},
        cookies={"RHOSOCIAL_ACCESS": token},
    )
    try:
        principal = await identity(request)
    finally:
        await identity.resolver.aclose()

    assert principal is not None
    assert principal.subject
    assert principal.claims.get("iss") == identity.resolver.config.issuer
