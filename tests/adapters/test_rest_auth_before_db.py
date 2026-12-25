# tests/adapters/test_rest_auth_before_db.py
"""The REST credential check: which identity mode, and what it costs.

The middleware order used to be the wrong way round: the connection scope was
the outermost layer, so a request with no key at all took a connection before
anyone looked at its ``Authorization`` header. An unauthenticated caller could
therefore hold a pooled connection for as long as they cared to send a body.

What these tests pin is the order, measured rather than described: the counting
database seam records every acquisition, and a request that carries no
credential must leave it at zero.

They also pin *which* credential opens the listener, because that is a
deployment decision (``GHAT_IDENTITY_SYSTEM``) rather than a request:

* ``local`` -- an opaque local token, resolved by the standalone identity's
  shared verifier: a digest lookup, the row's two ends, and the account row.
  A presented credential therefore costs exactly one read -- the price of a
  revocable credential -- and a missing one costs none;
* ``agentplane`` -- the console JWT the MCP surface accepts, verified by the
  same JWKS-backed verifier, with a scope check per route and a ``402``-free
  ``401`` that names the resource metadata document (plus a ``403`` for a token
  that lacks the route's scope).

The console cases use a real ``JwtTokenVerifier`` over a key set held in this
module: expired, wrong-audience and forged tokens go through the same code the
deployment runs, without a network call or a Keycloak.

The database here is a stub that counts and yields nothing, which is deliberate.
A route that gets *past* the check then fails on its models -- and that is fine:
the assertion is about what happened before the route ran, not about the route.
"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import jwt
import pytest
from conftest import FakeGithub
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm
from rhosocial.agentplane import PRM_PATH
from rhosocial.agentplane.security import AsyncJwksCache, JwtTokenVerifier

from rhosocial.github_actions_tracker.adapters.mcp.scopes import SCOPES
from rhosocial.github_actions_tracker.adapters.rest.app import create_app
from rhosocial.github_actions_tracker.authorization import AuthorizationService
from rhosocial.github_actions_tracker.config import Brand, IdentitySettings, get_settings
from rhosocial.github_actions_tracker.container import Container

TOKEN = "local-token-for-this-test"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
LOCAL_SCOPES = frozenset(SCOPES)

ISSUER = "https://id.canonical.example/realms/rhosocial"
PUBLIC = "https://ci.canonical.example"
JWKS_URI = ISSUER + IdentitySettings.JWKS_PATH
KEY_ID = "rest-test-key"
SUBJECT = "user-1"

BRAND = Brand()
IDENTITY_FIELDS = (
    IdentitySettings.SYSTEM_FIELD,
    IdentitySettings.ISSUER_FIELD,
    IdentitySettings.AUDIENCE_FIELD,
    IdentitySettings.JWKS_URI_FIELD,
    IdentitySettings.RESOURCE_FIELD,
    IdentitySettings.PUBLIC_URL_FIELD,
    IdentitySettings.ACCESS_COOKIE_FIELD,
)

#: One key pair for the module: minting it is the slowest thing here, and every
#: test signs with the same key the verifier's key set publishes.
_PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_PUBLISHED_KEY = json.loads(RSAAlgorithm.to_jwk(_PRIVATE_KEY.public_key()))
_PUBLISHED_KEY.update({"kid": KEY_ID, "use": "sig", "alg": "RS256"})


class CountingDatabase:
    """A database seam that counts the connections a request takes."""

    def __init__(self) -> None:
        self.acquisitions = 0

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[None]:
        self.acquisitions += 1
        yield None

    async def ping(self, *, timeout: float = 2.0) -> None:
        return None


class _LocalIdentity:
    """The standalone identity, with one issued token and a counting read.

    The real facade asks ``local_tokens`` and the account row through a
    connection; this double does the same borrow so the test can observe what a
    credential costs. It returns a principal with the whole scope vocabulary,
    which is what a per-user token may carry in a single-user deployment.
    """

    def __init__(self, database: CountingDatabase, token: str = TOKEN) -> None:
        self._database = database
        self._token = token
        self.checks = 0

    async def verify(self, presented: str | None) -> Any | None:
        if not presented:
            return None
        self.checks += 1
        async with self._database.connection():
            if presented != self._token:
                return None
            from rhosocial.agentplane import Principal

            return Principal(subject="7", scopes=LOCAL_SCOPES, issuer="local")


class _Directory:
    """The directory controller: one local user, recording the key it resolved."""

    def __init__(self, user_id: int = 7) -> None:
        self.user_id = user_id
        self.calls: list[tuple[str, str]] = []

    async def resolve(self, issuer: str, subject: str) -> SimpleNamespace:
        self.calls.append((issuer, subject))
        return SimpleNamespace(id=self.user_id, is_disabled=False)


class _Repositories:
    """The repository controller: records which access path it was asked for.

    ``None`` is the operator listing; a number is the per-user listing. That
    difference is how "the principal reached the controller" is observable
    without a database: the route answers unscoped for a credential that names
    no local user, and per user for a console token.
    """

    def __init__(self) -> None:
        self.calls: list[int | None] = []

    async def list_repositories(self) -> list:
        self.calls.append(None)
        return []

    async def list_repositories_for_user(self, user_id: int) -> list:
        self.calls.append(user_id)
        return []


def _verifier() -> JwtTokenVerifier:
    """The verifier the composition root builds, over this module's key set."""

    async def fetch(uri: str) -> dict:
        del uri  # one published key set; the URI only names it
        return {"keys": [_PUBLISHED_KEY]}

    return JwtTokenVerifier(
        AsyncJwksCache(JWKS_URI, fetch=fetch),
        issuer=ISSUER,
        resource=PUBLIC + IdentitySettings.MCP_PATH,
        audience=[IdentitySettings.DEFAULT_AUDIENCE],
    )


def _token(
    *,
    scope: str = "ghat.repos:read",
    audience: str = IdentitySettings.DEFAULT_AUDIENCE,
    expires_in: int = 300,
) -> str:
    """A console access token, signed by the key the verifier trusts."""
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "sub": SUBJECT,
        "aud": audience,
        "scope": scope,
        "iat": now,
        "exp": now + expires_in,
    }
    return jwt.encode(claims, _PRIVATE_KEY, algorithm="RS256", headers={"kid": KEY_ID})


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(autouse=True)
def _isolated_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test from "the deployment configured no identity block".

    The settings are read once per process and the conftest clears them around
    each test; this clears the *environment* so an ambient issuer cannot decide
    that the local-mode cases are console cases.
    """
    for field in IDENTITY_FIELDS:
        monkeypatch.delenv(BRAND.variable(field), raising=False)
        monkeypatch.delenv(BRAND.legacy(field), raising=False)
    for alias in (
        *IdentitySettings.ISSUER_ALIASES,
        *IdentitySettings.AUDIENCE_ALIASES,
        *IdentitySettings.RESOURCE_ALIASES,
        *IdentitySettings.PUBLIC_URL_ALIASES,
    ):
        monkeypatch.delenv(alias, raising=False)


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch):
    """The REST application over a counting database and one issued token.

    The identity is injected rather than built: a test that had to reach a real
    ``local_tokens`` table would need PostgreSQL for an assertion about the
    middleware order. The double borrows the same seam the real facade does,
    so the count is the middleware's own.
    """
    monkeypatch.setenv(IdentitySettings.SYSTEM_ENV, "local")
    get_settings.cache_clear()
    settings = get_settings()
    database = CountingDatabase()
    container = Container.build(
        settings=settings,
        database=database,  # type: ignore[arg-type]
        client=FakeGithub(),
        local_identity=_LocalIdentity(database),
    )
    container.authorization = AuthorizationService.from_settings(settings)
    return create_app(container)


@pytest.fixture
def console(monkeypatch: pytest.MonkeyPatch):
    """The REST application a console deployment assembles.

    The identity block selects ``agentplane``. The database-free fakes make the
    controller path observable without a database; the counting seam still
    watches the authenticator.
    """
    monkeypatch.setenv(IdentitySettings.SYSTEM_ENV, "agentplane")
    monkeypatch.setenv(IdentitySettings.ISSUER_ENV, ISSUER)
    monkeypatch.setenv(IdentitySettings.PUBLIC_URL_ENV, PUBLIC)
    get_settings.cache_clear()
    settings = get_settings()

    directory = _Directory()
    repositories = _Repositories()
    verifier = _verifier()
    container = SimpleNamespace(
        settings=settings,
        database=CountingDatabase(),
        authorization=AuthorizationService.from_settings(settings),
        identity_verifier=verifier,
        directory=directory,
        repository=repositories,
        local_identity=None,
    )
    return SimpleNamespace(
        app=create_app(container),  # type: ignore[arg-type]
        container=container,
        settings=settings,
        directory=directory,
        repositories=repositories,
        verifier=verifier,
    )


def _client(app) -> TestClient:
    """A client that reports what the server answered instead of re-raising it.

    ``raise_server_exceptions=False`` because the point of the "valid key" case
    is that the request got *past* authentication: past that point it reaches a
    route whose models have no backend, and the 500 that follows is the proof
    the scope was opened, not a failure of the assertion.
    """
    return TestClient(app, raise_server_exceptions=False)


# -- local mode: a token, and what it costs -----------------------------------


def test_an_unauthenticated_request_takes_no_connection(app) -> None:
    with _client(app) as client:
        response = client.get("/api/v1/latest-run", params={"repository": "acme/demo"})

    assert response.status_code == 401
    assert app.state.container.database.acquisitions == 0


def test_an_unknown_token_costs_one_read_and_is_401(app) -> None:
    """A presented credential is a row read: revocation is the price of it."""
    with _client(app) as client:
        response = client.get(
            "/api/v1/latest-run",
            params={"repository": "acme/demo"},
            headers={"Authorization": "Bearer not-the-token"},
        )

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == 'Bearer error="invalid_token"'
    assert app.state.container.database.acquisitions == 1


def test_a_valid_token_is_what_opens_the_scope(app) -> None:
    """The proof the order is right: the credential is checked, then served."""
    with _client(app) as client:
        response = client.get(
            "/api/v1/latest-run",
            params={"repository": "acme/demo"},
            headers=AUTH,
        )

    assert response.status_code != 401, "a valid token passed the check"
    assert app.state.container.local_identity.checks == 1
    # One read for the credential (local_tokens + the account row share it) and
    # one for the route's own query. The credential read is the middleware's.
    assert app.state.container.database.acquisitions == 2


def test_a_scrape_takes_no_connection(app) -> None:
    """/metrics is answered by the outermost middleware, before the scope."""
    with _client(app) as client:
        response = client.get("/metrics")

    assert response.status_code == 200
    assert app.state.container.database.acquisitions == 0


def test_a_probe_takes_no_connection(app) -> None:
    with _client(app) as client:
        response = client.get("/readyz")

    assert response.status_code == 200
    assert app.state.container.database.acquisitions == 0


def test_a_probe_reports_the_snapshot_without_failing_on_it(app) -> None:
    """Readiness carries the snapshot's state, and only the webhook surface fails."""
    with _client(app) as client:
        response = client.get("/readyz")

    body = response.json()
    assert response.status_code == 200
    assert body["checks"]["auth_cache"]["enabled"] is True
    assert body["checks"]["database"] == "ok"


def test_a_local_listener_without_an_identity_is_not_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """There is no open fallback: no identity assembled means 503, not "anyone"."""
    monkeypatch.setenv(IdentitySettings.SYSTEM_ENV, "local")
    get_settings.cache_clear()
    container = SimpleNamespace(
        authorization=AuthorizationService.from_settings(get_settings()),
        database=CountingDatabase(),
        settings=get_settings(),
    )
    refused = create_app(container)  # type: ignore[arg-type]

    with _client(refused) as client:
        response = client.get("/api/v1/latest-run", params={"repository": "acme/demo"})

    assert response.status_code == 503
    assert container.database.acquisitions == 0


def test_local_mode_builds_no_console_verifier_and_rejects_a_jwt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One identity system: the standalone mode has no JWT verification at all."""
    monkeypatch.setenv(IdentitySettings.SYSTEM_ENV, "local")
    get_settings.cache_clear()
    database = CountingDatabase()
    container = Container.build(
        settings=get_settings(),
        database=database,  # type: ignore[arg-type]
        client=FakeGithub(),
        local_identity=_LocalIdentity(database),
    )
    assert container.identity_verifier is None, "local mode must not build a JWKS verifier"

    app = create_app(container)
    with _client(app) as client:
        response = client.get(
            "/api/v1/latest-run",
            params={"repository": "acme/demo"},
            headers=_bearer(_token()),
        )

    # A JWT is just an unknown local token: one row read, refused, and no
    # challenge that would point a client at a discovery document this
    # deployment does not publish.
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == 'Bearer error="invalid_token"'
    assert app.state.container.database.acquisitions == 1


# -- console mode: the JWT the MCP surface accepts -----------------------------


def test_a_console_jwt_is_accepted_and_reaches_the_controller(console) -> None:
    """A valid token authenticates, and the principal scopes the controller."""
    with _client(console.app) as client:
        response = client.get("/api/v1/repositories", headers=_bearer(_token()))

    assert response.status_code == 200
    assert response.json() == []
    # The principal became the (issuer, subject) pair the directory resolved...
    assert console.directory.calls == [(ISSUER, SUBJECT)]
    # ...and the controller was asked for that user's rows, not the operator's.
    assert console.repositories.calls == [console.directory.user_id]


def test_the_console_credential_takes_no_connection(console) -> None:
    with _client(console.app) as client:
        client.get("/api/v1/repositories")
        refused = client.get("/api/v1/repositories", headers=_bearer(_token(expires_in=-3600)))

    assert refused.status_code == 401
    # A JWKS lookup is not a database borrow, and neither is a refusal.
    assert console.container.database.acquisitions == 0


def test_a_missing_console_token_is_401_naming_the_metadata_document(console) -> None:
    with _client(console.app) as client:
        response = client.get("/api/v1/repositories")

    assert response.status_code == 401
    challenge = response.headers["WWW-Authenticate"]
    assert challenge.startswith("Bearer ")
    assert f'resource_metadata="{PUBLIC}{PRM_PATH}"' in challenge
    # RFC 6750 §3.1: no credentials presented, so there is no failed attempt to
    # name -- the challenge carries no error code.
    assert "error=" not in challenge


def test_an_expired_console_token_is_401_not_403(console) -> None:
    with _client(console.app) as client:
        response = client.get("/api/v1/repositories", headers=_bearer(_token(expires_in=-3600)))

    assert response.status_code == 401
    challenge = response.headers["WWW-Authenticate"]
    assert 'error="invalid_token"' in challenge
    assert f'resource_metadata="{PUBLIC}{PRM_PATH}"' in challenge
    assert console.directory.calls == []


def test_a_token_for_another_audience_is_401(console) -> None:
    """``aud`` is the api id the issuer binds (``ghat``), not whatever it says."""
    with _client(console.app) as client:
        response = client.get(
            "/api/v1/repositories",
            headers=_bearer(_token(audience="some-other-service")),
        )

    assert response.status_code == 401
    assert 'error="invalid_token"' in response.headers["WWW-Authenticate"]
    assert console.repositories.calls == []


def test_an_under_scoped_console_token_is_403_naming_the_scope(console) -> None:
    """A valid token is still refused for a route it may not use -- but as 403."""
    with _client(console.app) as client:
        response = client.get(
            "/api/v1/repositories",
            headers=_bearer(_token(scope="ghat.status:read")),
        )

    assert response.status_code == 403
    challenge = response.headers["WWW-Authenticate"]
    assert 'error="insufficient_scope"' in challenge
    assert 'scope="ghat.repos:read"' in challenge
    # Refused before the route: neither the directory nor the controller ran.
    assert console.directory.calls == []
    assert console.repositories.calls == []


def test_the_console_mode_has_no_local_identity(console) -> None:
    """``agentplane`` mode never constructs the standalone verifier."""
    assert console.container.local_identity is None
    assert console.settings.identity.uses_local_identity is False

    with TestClient(console.app) as client:
        response = client.get("/api/v1/repositories", headers=_bearer(TOKEN))

    assert response.status_code == 401
    assert 'error="invalid_token"' in response.headers["WWW-Authenticate"]


def test_the_discovery_document_is_served_before_authentication(console) -> None:
    """The 401's challenge has to resolve on this listener itself."""
    with _client(console.app) as client:
        response = client.get(PRM_PATH)

    assert response.status_code == 200
    body = response.json()
    assert body["resource"] == PUBLIC
    assert body["authorization_servers"] == [ISSUER]
    assert "ghat.runs:write" in body["scopes_supported"]


def test_every_rest_route_declares_the_scope_it_needs() -> None:
    """No registered route may be reachable without a permission check."""
    from rhosocial.github_actions_tracker.adapters.rest.app import API_PREFIX, API_ROUTERS
    from rhosocial.github_actions_tracker.adapters.rest.scopes import RESTScopes

    # The assembly check the application runs: every route the listener
    # registers has an entry, and the templates agree with the table.
    RESTScopes.assert_declares(API_PREFIX, API_ROUTERS)
    routes = {
        (method, API_PREFIX + route.path)
        for router in API_ROUTERS
        for route in router.routes
        for method in (route.methods or ())
        if method != "HEAD"
    }
    assert routes, "the REST listener registers no API routes at all"
    assert routes <= set(RESTScopes.DECLARED)


def test_an_undeclared_route_is_refused_at_assembly() -> None:
    """A route added without a scope entry fails to assemble, not to authorize."""
    from rhosocial.github_actions_tracker.adapters.rest.scopes import RESTScopes

    class _Router:
        routes = (SimpleNamespace(path="/undeclared", methods={"POST"}),)

    with pytest.raises(ValueError, match="POST /api/v1/undeclared"):
        RESTScopes.assert_declares("/api/v1", (_Router(),))


def test_the_rest_scope_table_agrees_with_the_declared_rest_specs() -> None:
    """One vocabulary, not two: the listener and the spec slice must agree.

    The agentplane REST slice declares the scope of the same paths (it is the
    migration target of these routes). A route whose legacy entry and declared
    spec disagreed would admit a token on one surface and refuse it on the
    other, so the two tables are compared rather than trusted.
    """
    from rhosocial.github_actions_tracker.adapters.rest.scopes import RESTScopes
    from rhosocial.github_actions_tracker.agentplane_app import (
        capture_route_specs,
        job_route_specs,
        latest_run_spec,
        repository_route_specs,
        run_route_specs,
        token_route_specs,
        workflow_route_specs,
    )

    container = SimpleNamespace(
        query=object(),
        trigger=object(),
        repository=object(),
        token=object(),
        workflow=object(),
        capture_queue=object(),
    )
    specs = (
        latest_run_spec(container),
        *workflow_route_specs(container),
        *token_route_specs(container),
        *job_route_specs(container),
        *repository_route_specs(container),
        *run_route_specs(container),
        *capture_route_specs(container),
    )

    for spec in specs:
        key = (spec.rest.method, spec.rest.path)
        assert key in RESTScopes.DECLARED, f"{spec.id} has no entry in the REST scope table"
        assert RESTScopes.DECLARED[key] in spec.scopes, (
            f"{spec.id}: the listener says {RESTScopes.DECLARED[key]!r} but the spec "
            f"declares {sorted(spec.scopes)}"
        )
