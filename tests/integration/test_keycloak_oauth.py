# tests/integration/test_keycloak_oauth.py
"""Keycloak OAuth 2.1 against this project's MCP resource server.

Opt-in (``AP_KEYCLOAK_E2E=1`` plus bootstrap admin credentials). What runs:

1. discovery of the realm's OIDC endpoints;
2. a temporary confidential client with a service account, the realm's
   ``ghat.runs:read`` client scope and an audience mapper for this resource;
3. a real ``client_credentials`` token from Keycloak;
4. the token resolved by :class:`KeycloakCredentialSource` -- both as the
   library's ``Principal`` and as the SDK's ``AccessToken``;
5. the token used against this project's MCP ASGI app (``tools/list``);
6. refusal of a tampered token;
7. revocation at the issuer, and introspection reporting it inactive.

Why no interactive login: this realm requires TOTP for every user
(``Configure OTP`` is a default required action), and a script cannot complete
the OTP setup page -- the displayed secret is not standard base32, and clearing
the required action through the Admin API is reverted by Keycloak. The service
account exercises the same token verification path without a browser. A user
authorization-code flow (with PKCE and 2FA) is a manual browser step; the
``KeycloakCredentialSource`` is independent of the grant that produced the
token.

Note on revocation: this resource server verifies JWTs locally and never calls
the issuer, so a revoked access token stays accepted until it expires. That is
the design; the test pins the issuer-side fact (introspection) without claiming
the resource server knows it.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest

BASE = os.environ.get("AP_KEYCLOAK_URL", "http://127.0.0.1:8080").rstrip("/")
REALM = os.environ.get("AP_KEYCLOAK_REALM", "rhosocial")
ADMIN_USER = os.environ.get("AP_KEYCLOAK_ADMIN_USER", "")
ADMIN_PASSWORD = os.environ.get("AP_KEYCLOAK_ADMIN_PASSWORD", "")
RESOURCE = "http://127.0.0.1:8000/mcp"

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


class _Client:
    def __init__(self, uuid: str, client_id: str, secret: str) -> None:
        self.uuid = uuid
        self.client_id = client_id
        self.secret = secret


async def _scope_id(http: httpx.AsyncClient, headers: dict[str, str], name: str) -> str:
    response = await http.get(f"{BASE}/admin/realms/{REALM}/client-scopes", headers=headers)
    response.raise_for_status()
    for scope in response.json():
        if scope["name"] == name:
            return str(scope["id"])
    raise AssertionError(f"realm has no client scope {name!r}")


async def _provision(http: httpx.AsyncClient, headers: dict[str, str]) -> _Client:
    """One temporary service-account client scoped to this resource."""
    client_id = f"agentplane-oauth-{secrets.token_hex(4)}"
    secret = secrets.token_urlsafe(24)
    created = await http.post(
        f"{BASE}/admin/realms/{REALM}/clients",
        headers=headers,
        json={
            "clientId": client_id,
            "publicClient": False,
            "secret": secret,
            "serviceAccountsEnabled": True,
            "standardFlowEnabled": False,
            "directAccessGrantsEnabled": False,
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
    listed = await http.get(
        f"{BASE}/admin/realms/{REALM}/clients",
        headers=headers,
        params={"clientId": client_id},
    )
    uuid = listed.json()[0]["id"]

    for scope_name in ("ghat.runs:read",):
        scope = await _scope_id(http, headers, scope_name)
        assigned = await http.put(
            f"{BASE}/admin/realms/{REALM}/clients/{uuid}/default-client-scopes/{scope}",
            headers=headers,
        )
        assigned.raise_for_status()
    return _Client(uuid, client_id, secret)


async def _cleanup(http: httpx.AsyncClient, headers: dict[str, str], client: _Client) -> None:
    await http.delete(f"{BASE}/admin/realms/{REALM}/clients/{client.uuid}", headers=headers)


async def _token(http: httpx.AsyncClient, client: _Client) -> dict[str, Any]:
    response = await http.post(
        f"{ISSUER}/protocol/openid-connect/token",
        data={
            "grant_type": "client_credentials",
            "client_id": client.client_id,
            "client_secret": client.secret,
            "scope": "ghat.runs:read",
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


async def test_keycloak_token_reaches_the_tracker_mcp(http: httpx.AsyncClient) -> None:
    from rhosocial.github_actions_tracker.agentplane_oauth import keycloak_source

    headers = await _admin_headers(http)
    client = await _provision(http, headers)
    source = keycloak_source(ISSUER, RESOURCE)
    try:
        tokens = await _token(http, client)
        access = tokens["access_token"]

        principal = await source.verify(access)
        assert principal is not None
        assert principal.issuer == ISSUER
        assert "ghat.runs:read" in principal.scopes
        assert principal.expires_at and principal.expires_at > 0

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

        revoked = await http.post(
            f"{ISSUER}/protocol/openid-connect/revoke",
            data={
                "client_id": client.client_id,
                "client_secret": client.secret,
                "token": access,
                "token_type_hint": "access_token",
            },
        )
        assert revoked.status_code == 200
        introspection = await http.post(
            f"{ISSUER}/protocol/openid-connect/token/introspect",
            data={
                "client_id": client.client_id,
                "client_secret": client.secret,
                "token": access,
            },
        )
        assert introspection.json()["active"] is False
    finally:
        await source.aclose()
        await _cleanup(http, headers, client)
