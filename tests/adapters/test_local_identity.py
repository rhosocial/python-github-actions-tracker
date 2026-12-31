# tests/adapters/test_local_identity.py
"""The standalone identity a ``local`` deployment runs on.

``local`` mode runs the shared identity of ``rhosocial-user``: a username and
password sign the browser in, the signed cookie is re-checked against the
account on every page request, and REST and MCP accept one opaque token
verified by one shared ``AsyncLocalTokenVerifier``. There is no other
credential and no open endpoint.

Everything here is offline and quick: the identity tables live in a temporary
SQLite file, so no PostgreSQL server is needed, and the requests are driven
through the real ASGI apps. What is asserted is the join between the tracker
and the library -- the form, the cookie, the two surfaces and the qualified
DDL -- not the library's own behaviour, which its suite covers.
"""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio
from rhosocial.agentplane import PRM_PATH
from rhosocial.agentplane.security import ServiceConfig
from rhosocial.agentplane.shell.mcp import auth_settings

from rhosocial.github_actions_tracker.adapters.mcp.scopes import SCOPES, TOOL_SCOPES
from rhosocial.github_actions_tracker.adapters.rest.app import create_app
from rhosocial.github_actions_tracker.adapters.rest.middleware.auth import (
    RestAuthMiddleware,
)
from rhosocial.github_actions_tracker.adapters.web.app import create_web_app
from rhosocial.github_actions_tracker.adapters.web.local_login import LocalWebLogin
from rhosocial.github_actions_tracker.authorization import LocalIdentity
from rhosocial.github_actions_tracker.config import (
    Brand,
    IdentitySettings,
    LocalIdentitySettings,
    get_settings,
)
from rhosocial.github_actions_tracker.container import Container
from rhosocial.github_actions_tracker.models.impl.postgres.identity import IdentityTables
from rhosocial.github_actions_tracker.models.impl.postgres.migration import Provisioning
from rhosocial.github_actions_tracker.views import CaptureQueuePage, CaptureQueueSummary

IDENTITY_NAMES = tuple(
    name
    for field in (
        IdentitySettings.SYSTEM_FIELD,
        IdentitySettings.ISSUER_FIELD,
        IdentitySettings.AUDIENCE_FIELD,
        IdentitySettings.JWKS_URI_FIELD,
        IdentitySettings.RESOURCE_FIELD,
        IdentitySettings.PUBLIC_URL_FIELD,
        IdentitySettings.ACCESS_COOKIE_FIELD,
        LocalIdentitySettings.SESSION_SECRET_FIELD,
        LocalIdentitySettings.SESSION_COOKIE_FIELD,
        LocalIdentitySettings.SESSION_SECURE_FIELD,
        LocalIdentitySettings.SESSION_MAX_AGE_FIELD,
        LocalIdentitySettings.CSRF_COOKIE_FIELD,
    )
    for name in Brand().names(field)
) + (
    *IdentitySettings.ISSUER_ALIASES,
    *IdentitySettings.AUDIENCE_ALIASES,
    *IdentitySettings.RESOURCE_ALIASES,
    *IdentitySettings.PUBLIC_URL_ALIASES,
)

SESSION_COOKIE = "ghat_session"
CSRF_COOKIE = "ghat_csrf"
SECRET = "local-identity-test-secret"
PASSWORD = "correct horse battery staple"
TOKEN_SCOPE = "ghat.repos:read"


class CountingSeam:
    """The connection seam the identity queries borrow, and a count of it."""

    def __init__(self, backend: Any) -> None:
        self._backend = backend
        self.acquisitions = 0

    @asynccontextmanager
    async def connection(self):
        self.acquisitions += 1
        yield self._backend

    async def close(self) -> None:
        return None


class Queue:
    """A capture queue with nothing in it, enough to render the page."""

    async def summary(self) -> CaptureQueueSummary:
        return CaptureQueueSummary(total=0)

    async def page(self, *, state: str | None = None, limit: int = 50, offset: int = 0):
        return CaptureQueuePage(total=0)


class Repositories:
    """The repository controller: no rows, so the answer proves authentication."""

    async def list_repositories(self) -> list:
        return []

    async def list_repositories_for_user(self, user_id: int) -> list:
        return []


def _isolate(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start from "the deployment configured no identity block"."""
    for name in IDENTITY_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv(Brand.ENV, raising=False)


def _set_local(monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate(monkeypatch)
    monkeypatch.setenv("GHAT_IDENTITY_SYSTEM", "local")
    monkeypatch.setenv(LocalIdentitySettings.SESSION_SECRET_ENV, SECRET)
    monkeypatch.setenv(LocalIdentitySettings.SESSION_COOKIE_ENV, SESSION_COOKIE)
    monkeypatch.setenv(LocalIdentitySettings.CSRF_COOKIE_ENV, CSRF_COOKIE)
    # The test speaks plain HTTP to the in-process transport.
    monkeypatch.setenv(LocalIdentitySettings.SESSION_SECURE_ENV, "false")


@pytest_asyncio.fixture
async def site(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Any:
    """A standalone deployment: two accounts, a token and every surface."""
    pytest.importorskip("rhosocial.user.models.identity.token")
    import rhosocial.user.models.identity.models  # noqa: F401  (registers users)
    import rhosocial.user.models.identity.password  # noqa: F401
    import rhosocial.user.models.identity.profile  # noqa: F401
    import rhosocial.user.models.identity.token  # noqa: F401
    from rhosocial.activerecord.backend.impl.sqlite.backend import AsyncSQLiteBackend
    from rhosocial.activerecord.backend.impl.sqlite.config import SQLiteConnectionConfig
    from rhosocial.user.models.identity.models import AsyncUser
    from rhosocial.user.models.identity.password import AsyncPasswordAuth, set_password_async
    from rhosocial.user.models.identity.profile import AsyncProfileRecord, AsyncUserInfo
    from rhosocial.user.models.identity.token import AsyncLocalToken, AsyncLocalTokenIssuer
    from rhosocial.user.models.impl.postgres.schema import create_all_async

    models = (AsyncUser, AsyncUserInfo, AsyncPasswordAuth, AsyncLocalToken)
    _set_local(monkeypatch)
    get_settings.cache_clear()

    backend = AsyncSQLiteBackend(
        connection_config=SQLiteConnectionConfig(database=str(tmp_path / "identity.sqlite3"))
    )
    await backend.connect()
    await backend.introspect_and_adapt()
    try:
        await create_all_async(backend, sources=list(models))
        for model in models:
            model.__backend__ = backend

        alice = await AsyncProfileRecord.create("alice", "alice@example.test")
        await set_password_async(alice, PASSWORD)
        bob = await AsyncProfileRecord.create("bob", "bob@example.test", status="disabled")
        await set_password_async(bob, PASSWORD)

        issued = await AsyncLocalTokenIssuer.issue(alice.id, [TOKEN_SCOPE])
        revoked = await AsyncLocalTokenIssuer.issue(alice.id, [TOKEN_SCOPE])
        await AsyncLocalTokenIssuer.revoke(token=revoked.token)
        under_scoped = await AsyncLocalTokenIssuer.issue(alice.id, ["ghat.status:read"])

        settings = get_settings()
        seam = CountingSeam(backend)
        local = LocalIdentity.from_settings(settings, database=seam)
        login = LocalWebLogin(local=local, settings=settings)

        async def readiness(**kwargs: Any) -> dict:
            return {"ready": True, "checks": {"database": "ok"}}

        container = SimpleNamespace(
            settings=settings,
            database=seam,
            local_identity=local,
            identity_verifier=None,
            directory=None,
            repository=Repositories(),
            capture_queue=Queue(),
            readiness=readiness,
        )
        web = create_web_app(
            container,
            store=SimpleNamespace(),
            identity_resolver=login.resolve,
            authorize=lambda request: getattr(request.state, "principal", None) is not None,
            login_surface=login,
        )
        rest = create_app(container)
        yield SimpleNamespace(
            backend=backend,
            seam=seam,
            settings=settings,
            local=local,
            login=login,
            container=container,
            web=web,
            rest=rest,
            alice=alice,
            bob=bob,
            token=issued.token,
            revoked=revoked.token,
            under_scoped=under_scoped.token,
            async_client=_client,
        )
    finally:
        for model in models:
            model.__backend__ = None
        await backend.disconnect()


@asynccontextmanager
async def _client(app: Any):
    """One browser against an ASGI app, keeping its cookies."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        yield client


async def _sign_in(client: Any, username: str, password: str = PASSWORD) -> Any:
    """Fetch the form's CSRF token, then submit the credentials."""
    form = await client.get("/auth/login")
    match = re.search(r'name="csrf_token" value="([^"]+)"', form.text)
    assert match, "the login form must echo its double-submit token"
    return await client.post(
        "/auth/login",
        data={
            "username": username,
            "password": password,
            "csrf_token": match.group(1),
            "next": "/admin/capture",
        },
    )


# -- the form and the browser session ------------------------------------------


async def test_the_login_form_is_served_on_this_origin(site: Any) -> None:
    """The same origin, the shared stylesheet, and both cookie names."""
    async with _client(site.web) as client:
        page = await client.get("/auth/login")
        assets = await client.get("/static/webui/tokens.css")

    assert page.status_code == 200
    assert 'name="username"' in page.text and 'name="password"' in page.text
    # The page is the library's, extending this application's shell: it links
    # the design system this process serves, so an isolated network renders it.
    assert "/static/webui/tokens.css" in page.text
    assert assets.status_code == 200
    assert SESSION_COOKIE in page.headers.get("set-cookie", "") or CSRF_COOKIE in (
        page.headers.get("set-cookie", "")
    )


async def test_a_username_signs_in_and_a_page_renders(site: Any) -> None:
    async with _client(site.web) as client:
        anonymous = await client.get("/admin/capture")
        assert anonymous.status_code == 303
        assert anonymous.headers["location"].startswith("/auth/login")

        signed = await _sign_in(client, "alice")
        assert signed.status_code == 303
        assert signed.headers["location"] == "/admin/capture"
        cookie = signed.headers["set-cookie"].lower()
        # Host-only: no ``Domain=``. The session is this process's own origin.
        assert "domain=" not in cookie
        assert "httponly" in cookie
        assert "samesite=lax" in cookie

        page = await client.get("/admin/capture")
        assert page.status_code == 200
        assert "Capture queue" in page.text


async def test_a_disabled_account_is_refused_at_login(site: Any) -> None:
    async with _client(site.web) as client:
        refused = await _sign_in(client, "bob")

    assert refused.status_code == 403
    assert "auth.user_disabled" in refused.text
    assert SESSION_COOKIE not in ("").join(refused.headers.get_list("set-cookie"))


# -- the opaque token, on both bearer surfaces ---------------------------------


async def test_a_local_token_authorises_rest(site: Any) -> None:
    async with _client(site.rest) as client:
        accepted = await client.get(
            "/api/v1/repositories", headers={"Authorization": f"Bearer {site.token}"}
        )
        revoked = await client.get(
            "/api/v1/repositories", headers={"Authorization": f"Bearer {site.revoked}"}
        )
        under_scoped = await client.get(
            "/api/v1/repositories",
            headers={"Authorization": f"Bearer {site.under_scoped}"},
        )
        anonymous = await client.get("/api/v1/repositories")

    assert accepted.status_code == 200
    assert accepted.json() == []
    assert revoked.status_code == 401
    assert under_scoped.status_code == 403, "a valid token still needs the route's scope"
    assert anonymous.status_code == 401


async def test_rest_and_mcp_share_one_local_token_verifier(
    site: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One verifier object, not one per surface.

    Two instances would mean two account readers and two places a revocation
    could be seen by only one of them.
    """
    import rhosocial.agentplane.shell.mcp as mcp_shell

    from rhosocial.github_actions_tracker.adapters.mcp.server import create_mcp_app

    composed = [item for item in site.rest.user_middleware if item.cls is RestAuthMiddleware]
    assert composed, "the REST listener authenticates through the middleware"
    assert composed[0].kwargs["local"] is site.local

    captured: dict[str, Any] = {}

    def fake_build(server, *, config, verifier, **kwargs):  # noqa: ANN001, ANN202
        del server, config, kwargs
        captured["verifier"] = verifier
        return object()

    monkeypatch.setattr(mcp_shell, "build_mcp_app", fake_build)
    create_mcp_app(container=site.container, backchannel=False)

    assert captured["verifier"] is site.local, "MCP got the facade REST was handed"
    assert composed[0].kwargs["local"].verifier is site.local.verifier


def _sdk_application(app: Any) -> Any:
    """The SDK's Starlette app, under the framework's wrappers."""
    current = app
    seen: set[int] = set()
    while id(current) not in seen:
        seen.add(id(current))
        inner = getattr(current, "_app", None)
        if inner is None:
            break
        current = inner
    return current


async def test_a_local_token_authorises_mcp(site: Any) -> None:
    """The real transport answers 200 with a valid token and 401 with a revoked one."""
    from mcp.server import MCPServer
    from mcp.server.transport_security import TransportSecuritySettings
    from rhosocial.agentplane.shell.mcp import build_mcp_app

    resource = "http://127.0.0.1:8001/mcp"
    server = MCPServer(
        name="local identity probe",
        auth=auth_settings("http://127.0.0.1:8001", resource),
        token_verifier=site.local,
    )
    app = build_mcp_app(
        server,
        config=ServiceConfig(resource=resource, scopes=SCOPES, tool_scopes=TOOL_SCOPES),
        verifier=site.local,
        resolve_projection=False,
        # The in-process transport dials ``testserver``; the SDK's rebinding
        # allowlist is derived from the published resource at deployment time.
        transport_security=TransportSecuritySettings(
            allowed_hosts=["testserver"], allowed_origins=[]
        ),
    )
    sdk = _sdk_application(app)
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    headers = {"Accept": "application/json, text/event-stream"}

    async with sdk.router.lifespan_context(sdk):
        async with _client(app) as client:
            accepted = await client.post(
                "/mcp",
                json=body,
                headers={**headers, "Authorization": f"Bearer {site.token}"},
            )
            revoked = await client.post(
                "/mcp",
                json=body,
                headers={**headers, "Authorization": f"Bearer {site.revoked}"},
            )
            anonymous = await client.post("/mcp", json=body, headers=headers)
            discovery = await client.get(PRM_PATH)

    assert accepted.status_code == 200
    assert '"tools"' in accepted.text
    assert revoked.status_code == 401
    assert anonymous.status_code == 401
    assert discovery.status_code == 404, "a self-issuing service publishes no PRM"


# -- readiness asks the right question -----------------------------------------


async def test_the_local_prm_is_a_404_without_touching_the_database(site: Any) -> None:
    """There is no authorization server to discover, and no row to read for it."""
    before = site.seam.acquisitions
    async with _client(site.rest) as client:
        response = await client.get(PRM_PATH)

    assert response.status_code == 404
    assert site.seam.acquisitions == before


# -- DDL: the library's own queries, in this deployment's schema ----------------


def test_the_identity_tables_are_provisioned_in_the_deployment_schema() -> None:
    pytest.importorskip("rhosocial.user.models.impl.postgres.schema")
    from rhosocial.activerecord.backend.impl.postgres.dialect import PostgresDialect

    from rhosocial.github_actions_tracker.models.impl.postgres import schema

    provisioning = Provisioning(PostgresDialect(schema.POSTGRES_VERSION), "ghat")
    sql = "\n".join(statement for statement, _params in provisioning.statements())
    commands = "\n".join(provisioning.commands())

    for table in IdentityTables.TABLES:
        assert f'CREATE TABLE IF NOT EXISTS "ghat"."{table}"' in sql

    # Foreign keys follow the schema too: a ``REFERENCES "users"`` bound to
    # ``search_path`` would attach the identity to whichever schema it resolved.
    assert 'REFERENCES "ghat"."users"("id") ON DELETE CASCADE' in sql
    assert sql.count('REFERENCES "ghat"."users"("id")') >= 3

    assert "rhosocial.user.models.impl.postgres.schema.create_table" in commands
    assert "--param table=users --param schema=ghat" in commands
    assert "--param table=local_tokens --param schema=ghat" in commands


# -- agentplane mode never constructs the local identity ------------------------


def test_agentplane_mode_never_builds_the_standalone_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The console deployment must not even construct the local verifier.

    A secret left in an old environment is not a reason to read ``local_tokens``
    from a deployment whose tokens are Keycloak's.
    """
    _isolate(monkeypatch)
    monkeypatch.setenv(IdentitySettings.SYSTEM_ENV, "agentplane")
    monkeypatch.setenv(IdentitySettings.ISSUER_ENV, "https://id.example/realms/rhosocial")
    monkeypatch.setenv(IdentitySettings.PUBLIC_URL_ENV, "https://ci.example")
    # The secret is set on purpose: the selector, not the presence of a secret,
    # decides which identity system a deployment runs.
    monkeypatch.setenv(LocalIdentitySettings.SESSION_SECRET_ENV, SECRET)
    get_settings.cache_clear()

    def refuse(cls, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("agentplane mode constructed the standalone identity")

    monkeypatch.setattr(LocalIdentity, "from_settings", classmethod(refuse))
    container = Container.build(settings=get_settings())
    assert container.local_identity is None
    assert container.identity_verifier is not None

    from rhosocial.github_actions_tracker.adapters.mcp.server import create_mcp_app

    # The MCP branch order is what keeps it that way: OAuth is decided before
    # the local block is ever consulted.
    captured: dict[str, Any] = {}

    import rhosocial.agentplane.shell.mcp as mcp_shell

    def fake_build(server, *, config, verifier, **kwargs):  # noqa: ANN001, ANN202
        del server, config, kwargs
        captured["verifier"] = verifier
        return object()

    monkeypatch.setattr(mcp_shell, "build_mcp_app", fake_build)
    create_mcp_app(container=container, backchannel=False)

    assert captured["verifier"] is container.identity_verifier
