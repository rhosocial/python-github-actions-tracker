# tests/integration/test_keycloak_oauth.py
"""The complete Keycloak OAuth 2.1 flow, used against the tracker's MCP server.

Opt-in (``AP_KEYCLOAK_E2E=1`` plus bootstrap admin credentials). What runs:

1. discovery of the realm's OIDC endpoints;
2. authorization request with PKCE (S256) for a temporary public client;
3. the real login form (username/password), exactly as a browser would;
4. code exchange for access / refresh / id tokens;
5. the access token used against this project's MCP ASGI app (tools/list);
6. refresh, then revocation -- after which the refresh grant is refused.

The access token itself stays valid until it expires: this resource server
verifies JWTs locally and never asks the issuer, which is the design (a revoked
access token is a Keycloak-side fact until expiry).
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import secrets
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

BASE = os.environ.get("AP_KEYCLOAK_URL", "http://127.0.0.1:8080").rstrip("/")
REALM = os.environ.get("AP_KEYCLOAK_REALM", "rhosocial")
ADMIN_USER = os.environ.get("AP_KEYCLOAK_ADMIN_USER", "")
ADMIN_PASSWORD = os.environ.get("AP_KEYCLOAK_ADMIN_PASSWORD", "")
RESOURCE = "http://127.0.0.1:8000/mcp"
REDIRECT_URI = "http://127.0.0.1:8000/callback"

pytestmark = pytest.mark.skipif(
    os.environ.get("AP_KEYCLOAK_E2E") != "1" or not (ADMIN_USER and ADMIN_PASSWORD),
    reason=(
        "set AP_KEYCLOAK_E2E=1 and AP_KEYCLOAK_ADMIN_USER/PASSWORD to run "
        "against a local Keycloak"
    ),
)

ISSUER = f"{BASE}/realms/{REALM}"


@pytest.fixture()
async def http() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(timeout=20.0) as client:
        yield client


async def _admin_headers(http: httpx.AsyncClient) -> dict[str, str]:
    response = await http.post(
        f"{BASE}/realms/master/protocol/openid-connect/token",
        data={
            "grant_type": "password",
            "client_id": "admin-cli",
            "username": ADMIN_USER,
            "password": ADMIN_PASSWORD,
        },
    )
    response.raise_for_status()
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


class _Grant:
    def __init__(self, client_id: str, username: str, password: str) -> None:
        self.client_id = client_id
        self.username = username
        self.password = password


async def _provision(http: httpx.AsyncClient, headers: dict[str, str]) -> _Grant:
    """One temporary public client (PKCE) and one temporary user."""
    suffix = secrets.token_hex(4)
    client_id = f"agentplane-oauth-{suffix}"
    username = f"agentplane-oauth-{suffix}"
    password = secrets.token_urlsafe(20)

    created = await http.post(
        f"{BASE}/admin/realms/{REALM}/clients",
        headers=headers,
        json={
            "clientId": client_id,
            "publicClient": True,
            "standardFlowEnabled": True,
            "directAccessGrantsEnabled": False,
            "redirectUris": [REDIRECT_URI],
            "webOrigins": ["http://127.0.0.1:8000"],
            "protocolMappers": [
                {
                    "name": "agentplane-resource",
                    "protocol": "openid-connect",
                    "protocolMapper": "oidc-audience-mapper",
                    "config": {
                        "included.custom.audience": RESOURCE,
                        "access.token.claim": "true",
                        "id.token.claim": "false",
                    },
                }
            ],
        },
    )
    created.raise_for_status()

    user = await http.post(
        f"{BASE}/admin/realms/{REALM}/users",
        headers=headers,
        json={
            "username": username,
            "enabled": True,
            "email": f"{username}@example.invalid",
            "emailVerified": True,
            "requiredActions": [],
            "credentials": [{"type": "password", "value": password, "temporary": False}],
        },
    )
    user.raise_for_status()
    return _Grant(client_id, username, password)


async def _cleanup(http: httpx.AsyncClient, headers: dict[str, str], grant: _Grant) -> None:
    clients = await http.get(
        f"{BASE}/admin/realms/{REALM}/clients",
        headers=headers,
        params={"clientId": grant.client_id},
    )
    for client in clients.json():
        await http.delete(f"{BASE}/admin/realms/{REALM}/clients/{client['id']}", headers=headers)
    users = await http.get(
        f"{BASE}/admin/realms/{REALM}/users",
        headers=headers,
        params={"username": grant.username},
    )
    for user in users.json():
        await http.delete(f"{BASE}/admin/realms/{REALM}/users/{user['id']}", headers=headers)


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return verifier, challenge


async def _login(http: httpx.AsyncClient, grant: _Grant, challenge: str) -> str:
    """Drive authorize -> login form -> redirect; return the authorization code."""
    authorize = await http.get(
        f"{ISSUER}/protocol/openid-connect/auth",
        params={
            "client_id": grant.client_id,
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "scope": "openid ghat.runs:read",
            "state": "e2e",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
    )
    assert authorize.status_code == 200
    form = re.search(r'<form[^>]*id="kc-form-login"[^>]*>', authorize.text)
    assert form is not None, "Keycloak did not render the login form"
    action = re.search(r'action="([^"]+)"', form.group(0))
    assert action is not None

    submitted = await http.post(
        action.group(1).replace("&amp;", "&"),
        data={"username": grant.username, "password": grant.password},
        follow_redirects=False,
    )
    assert submitted.status_code in (302, 303), (
        f"login did not redirect ({submitted.status_code}); a required action "
        "may be pending for the test user"
    )
    location = submitted.headers["location"]
    code = parse_qs(urlparse(location).query).get("code")
    assert code, f"no authorization code in {location!r}"
    return code[0]


async def _tokens(http: httpx.AsyncClient, grant: _Grant, code: str, verifier: str) -> dict:
    response = await http.post(
        f"{ISSUER}/protocol/openid-connect/token",
        data={
            "grant_type": "authorization_code",
            "client_id": grant.client_id,
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "code_verifier": verifier,
        },
    )
    response.raise_for_status()
    return dict(response.json())


def _mcp_app(source: Any) -> Any:
    from types import SimpleNamespace

    from mcp.server.transport_security import TransportSecuritySettings
    from rhosocial.mcpserver import ServiceConfig, auth_settings, build_mcp_app

    from rhosocial.github_actions_tracker.adapters.mcp.scopes import SCOPES, TOOL_SCOPES
    from rhosocial.github_actions_tracker.adapters.mcp.server import create_mcp_server

    server = create_mcp_server(
        auth=auth_settings(ISSUER, RESOURCE),
        token_verifier=source,
        container=SimpleNamespace(),
    )
    return build_mcp_app(
        server,
        config=ServiceConfig(resource=RESOURCE, scopes=SCOPES, tool_scopes=TOOL_SCOPES),
        verifier=source,
        resolve_projection=False,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )


async def _list_tools(app: Any, access_token: str) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
        return await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": "2026-07-28",
            },
        )


async def test_full_oauth_flow_reaches_the_tracker_mcp(http: httpx.AsyncClient) -> None:
    from rhosocial.github_actions_tracker.agentplane_oauth import keycloak_source

    headers = await _admin_headers(http)
    grant = await _provision(http, headers)
    source = keycloak_source(ISSUER, RESOURCE)
    try:
        verifier, challenge = _pkce()
        code = await _login(http, grant, challenge)
        tokens = await _tokens(http, grant, code, verifier)

        access = tokens["access_token"]
        assert tokens["refresh_token"]
        assert tokens["id_token"]
        claims = _claims(access)
        assert claims["iss"] == ISSUER
        assert RESOURCE in _audience(claims)
        assert "ghat.runs:read" in claims.get("scope", "").split()

        # 5. the access token against this project's MCP app
        app = _mcp_app(source)
        response = await _list_tools(app, access)
        assert response.status_code == 200, response.text
        assert "ci_status" in response.text
        assert "find_runs" in response.text

        # a token that does not verify is a 401 with a challenge
        refused = await _list_tools(app, access[:-4] + "aaaa")
        assert refused.status_code == 401
        assert "www-authenticate" in refused.headers

        # 6. refresh, then revoke and watch the refresh grant die
        refreshed = await http.post(
            f"{ISSUER}/protocol/openid-connect/token",
            data={
                "grant_type": "refresh_token",
                "client_id": grant.client_id,
                "refresh_token": tokens["refresh_token"],
            },
        )
        refreshed.raise_for_status()
        assert refreshed.json()["access_token"] != access

        revoked = await http.post(
            f"{ISSUER}/protocol/openid-connect/revoke",
            data={
                "client_id": grant.client_id,
                "token": refreshed.json()["refresh_token"],
                "token_type_hint": "refresh_token",
            },
        )
        assert revoked.status_code == 200
        after = await http.post(
            f"{ISSUER}/protocol/openid-connect/token",
            data={
                "grant_type": "refresh_token",
                "client_id": grant.client_id,
                "refresh_token": refreshed.json()["refresh_token"],
            },
        )
        assert after.status_code == 400
    finally:
        await source.aclose()
        await _cleanup(http, headers, grant)


def _claims(token: str) -> dict[str, Any]:
    import jwt

    return dict(jwt.decode(token, options={"verify_signature": False}))


def _audience(claims: dict[str, Any]) -> list[str]:
    aud = claims.get("aud", [])
    return [aud] if isinstance(aud, str) else list(aud)
