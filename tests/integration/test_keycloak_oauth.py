# tests/integration/test_keycloak_oauth.py
"""The complete Keycloak OAuth 2.1 authorization-code flow into this MCP server.

Opt-in (``AP_KEYCLOAK_E2E=1`` plus bootstrap admin credentials). What runs:

1. discovery of the realm's OIDC endpoints;
2. authorization request with PKCE (S256) for a temporary public client;
3. the real login form (username/password) -- no TOTP, so it is automatable;
4. code exchange for access / refresh / id tokens;
5. the access token resolved by :class:`KeycloakCredentialSource` -- both as
   the library's ``Principal`` and as the SDK's ``AccessToken``;
6. the token used against this project's MCP ASGI app (``tools/list``);
7. refusal of a tampered token;
8. refresh, revocation, and the refused refresh afterwards.

The realm no longer forces TOTP: ``Configure OTP`` is enabled but not a
default required action, so a password login is enough and the whole flow can
be driven by a script.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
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


class _User:
    def __init__(self, client_id: str, username: str, password: str) -> None:
        self.client_id = client_id
        self.username = username
        self.password = password


async def _scope_id(http: httpx.AsyncClient, headers: dict[str, str], name: str) -> str:
    response = await http.get(f"{BASE}/admin/realms/{REALM}/client-scopes", headers=headers)
    response.raise_for_status()
    for scope in response.json():
        if scope["name"] == name:
            return str(scope["id"])
    raise AssertionError(f"realm has no client scope {name!r} (replay the realm JSON)")


async def _provision(http: httpx.AsyncClient, headers: dict[str, str]) -> _User:
    """One temporary public client (PKCE) and one temporary user."""
    suffix = secrets.token_hex(4)
    client_id = f"agentplane-oauth-{suffix}"
    username = f"oauth-{suffix}"
    password = "Agentplane-demo-123"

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

    uuid = (
        await http.get(
            f"{BASE}/admin/realms/{REALM}/clients",
            headers=headers,
            params={"clientId": client_id},
        )
    ).json()[0]["id"]
    for name in ("ghat.runs:read", "ghat.repos:read"):
        scope = await _scope_id(http, headers, name)
        assigned = await http.put(
            f"{BASE}/admin/realms/{REALM}/clients/{uuid}/default-client-scopes/{scope}",
            headers=headers,
        )
        assigned.raise_for_status()
    return _User(client_id, username, password)


async def _cleanup(http: httpx.AsyncClient, headers: dict[str, str], user: _User) -> None:
    clients = (
        await http.get(
            f"{BASE}/admin/realms/{REALM}/clients",
            headers=headers,
            params={"clientId": user.client_id},
        )
    ).json()
    for client in clients:
        await http.delete(f"{BASE}/admin/realms/{REALM}/clients/{client['id']}", headers=headers)
    users = (
        await http.get(
            f"{BASE}/admin/realms/{REALM}/users",
            headers=headers,
            params={"username": user.username},
        )
    ).json()
    for item in users:
        await http.delete(f"{BASE}/admin/realms/{REALM}/users/{item['id']}", headers=headers)


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return verifier, challenge


async def _authorization_code(http: httpx.AsyncClient, user: _User, challenge: str) -> str:
    """Drive authorize -> login form -> redirect; return the code."""
    authorize = await http.get(
        f"{ISSUER}/protocol/openid-connect/auth",
        params={
            "client_id": user.client_id,
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "scope": "openid ghat.runs:read ghat.repos:read",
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

    # Keycloak marks its cookies Secure even on plain-HTTP localhost, where the
    # jar would then refuse to send them. They are loopback cookies; un-mark them.
    for cookie in http.cookies.jar:
        cookie.secure = False
    submitted = await http.post(
        action.group(1).replace("&amp;", "&"),
        data={"username": user.username, "password": user.password, "credentialId": ""},
        follow_redirects=False,
    )
    assert submitted.status_code in (
        302,
        303,
    ), f"login did not redirect ({submitted.status_code}); is OTP forced again?"
    location = submitted.headers["location"]
    code = parse_qs(urlparse(location).query).get("code")
    assert code, f"no authorization code in {location!r}"
    return code[0]


async def _exchange(
    http: httpx.AsyncClient, user: _User, code: str, verifier: str
) -> dict[str, Any]:
    response = await http.post(
        f"{ISSUER}/protocol/openid-connect/token",
        data={
            "grant_type": "authorization_code",
            "client_id": user.client_id,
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


@asynccontextmanager
async def _lifespan(app: Any) -> AsyncIterator[None]:
    """Run the ASGI lifespan (the SDK's session manager needs its task group)."""
    import asyncio

    inbox: asyncio.Queue = asyncio.Queue()
    outbox: asyncio.Queue = asyncio.Queue()

    async def receive() -> Any:
        return await inbox.get()

    async def send(message: Any) -> None:
        await outbox.put(message)

    task = asyncio.create_task(app({"type": "lifespan", "asgi": {"version": "3.0"}}, receive, send))
    await inbox.put({"type": "lifespan.startup"})
    started = await outbox.get()
    assert started["type"] == "lifespan.startup.complete", started
    try:
        yield
    finally:
        await inbox.put({"type": "lifespan.shutdown"})
        stopped = await outbox.get()
        assert stopped["type"] == "lifespan.shutdown.complete", stopped
        await task


async def _list_tools(app: Any, access_token: str) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
        return await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/list",
                "params": {
                    "_meta": {
                        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                        "io.modelcontextprotocol/clientCapabilities": {},
                    }
                },
            },
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": "2026-07-28",
                "Mcp-Method": "tools/list",
            },
        )


async def test_full_oauth_code_flow_reaches_the_tracker_mcp(http: httpx.AsyncClient) -> None:
    from rhosocial.github_actions_tracker.agentplane_oauth import keycloak_source

    headers = await _admin_headers(http)
    user = await _provision(http, headers)
    source = keycloak_source(ISSUER, RESOURCE)
    try:
        verifier, challenge = _pkce()
        code = await _authorization_code(http, user, challenge)
        tokens = await _exchange(http, user, code, verifier)
        access = tokens["access_token"]
        assert tokens.get("refresh_token")
        assert tokens.get("id_token")

        claims = jwt.decode(access, options={"verify_signature": False})
        assert claims["iss"] == ISSUER
        audience = claims.get("aud", [])
        assert RESOURCE in ([audience] if isinstance(audience, str) else audience)
        assert "ghat.runs:read" in claims.get("scope", "").split()

        principal = await source.verify(access)
        assert principal is not None
        assert principal.issuer == ISSUER
        assert principal.central_user_id == claims["sub"]
        assert "ghat.runs:read" in principal.scopes

        sdk_token = await source.verify_token(access)
        assert sdk_token is not None
        assert sdk_token.subject == principal.central_user_id

        app = _mcp_app(source)
        async with _lifespan(app):
            response = await _list_tools(app, access)
            assert response.status_code == 200, response.text
            assert "ci_status" in response.text
            assert "find_runs" in response.text

            refused = await _list_tools(app, access[:-4] + "aaaa")
            assert refused.status_code == 401
            assert "www-authenticate" in refused.headers

        refreshed = await http.post(
            f"{ISSUER}/protocol/openid-connect/token",
            data={
                "grant_type": "refresh_token",
                "client_id": user.client_id,
                "refresh_token": tokens["refresh_token"],
            },
        )
        refreshed.raise_for_status()
        assert refreshed.json()["access_token"] != access

        await http.post(
            f"{ISSUER}/protocol/openid-connect/revoke",
            data={
                "client_id": user.client_id,
                "token": refreshed.json()["refresh_token"],
                "token_type_hint": "refresh_token",
            },
        )
        after = await http.post(
            f"{ISSUER}/protocol/openid-connect/token",
            data={
                "grant_type": "refresh_token",
                "client_id": user.client_id,
                "refresh_token": refreshed.json()["refresh_token"],
            },
        )
        assert after.status_code == 400
    finally:
        await source.aclose()
        await _cleanup(http, headers, user)
