# tests/adapters/test_rest_local_identity.py
"""REST authentication in ``GHAT_IDENTITY_MODE=local``.

The local identity application is authoritative: REST accepts its opaque access
tokens (``Authorization: Bearer``) and its browser session cookie
(``RHOSOCIAL_SESSION``), and never falls back to ``GHAT_API_KEY`` -- a
configured static key is ignored, not a second way in.

The two connection counters pin the ordering: authentication may open the
identity pool, and must leave the tracker's own pool untouched until a request
is accepted.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import FakeGithub
from fastapi.testclient import TestClient

from rhosocial.github_actions_tracker.adapters.rest.app import create_app
from rhosocial.github_actions_tracker.config import get_settings
from rhosocial.github_actions_tracker.container import Container

API_KEY = "test-api-key"
AUTH = {"Authorization": f"Bearer {API_KEY}"}

#: The local identity application is an optional extra; these cases need it.
auth_module = pytest.importorskip("rhosocial.user.app.local.auth")


class CountingDatabase:
    """A database seam that counts tracker and identity acquisitions apart."""

    def __init__(self) -> None:
        self.acquisitions = 0
        self.identity_acquisitions = 0

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[None]:
        self.acquisitions += 1
        yield None

    @asynccontextmanager
    async def identity_connection(self) -> AsyncIterator[None]:
        self.identity_acquisitions += 1
        yield None

    async def ping(self, *, timeout: float = 2.0) -> None:
        return None


class _User:
    def __init__(self, user_id: int) -> None:
        self.id = user_id


class _Token:
    def __init__(self, scopes: str) -> None:
        self.id = 11
        self.scopes = scopes
        self.expires_at: datetime | None = None


def _authenticated(user_id: int, scopes: str = "") -> Any:
    return SimpleNamespace(
        user=_User(user_id),
        token=_Token(scopes),
        session=SimpleNamespace(elevated_until=None),
    )


@pytest.fixture
def local_app(monkeypatch: pytest.MonkeyPatch):
    """A REST app in local mode, with a static key set on purpose (to ignore it)."""
    monkeypatch.setenv("GHAT_IDENTITY_MODE", "local")
    monkeypatch.delenv("GHAT_OAUTH_ISSUER", raising=False)
    monkeypatch.setenv("GHAT_API_KEY", API_KEY)
    get_settings.cache_clear()

    async def authenticate_access_token(raw: str):
        return _authenticated(7, "ghat.runs:read") if raw == "rs_t_good" else None

    async def authenticate_session(raw: str):
        return _authenticated(8) if raw == "rs_s_good" else None

    monkeypatch.setattr(auth_module, "authenticate_access_token_async", authenticate_access_token)
    monkeypatch.setattr(auth_module, "authenticate_session_async", authenticate_session)

    database = CountingDatabase()
    container = Container.build(database=database, client=FakeGithub())  # type: ignore[arg-type]
    return create_app(container), database


def _client(app) -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


def test_no_credential_is_unauthorized_and_opens_nothing(local_app) -> None:
    app, database = local_app
    with _client(app) as client:
        response = client.get("/api/v1/latest-run", params={"repository": "acme/demo"})

    assert response.status_code == 401
    assert database.acquisitions == 0
    assert database.identity_acquisitions == 0


def test_a_wrong_bearer_costs_only_an_identity_lookup(local_app) -> None:
    app, database = local_app
    with _client(app) as client:
        response = client.get(
            "/api/v1/latest-run",
            params={"repository": "acme/demo"},
            headers={"Authorization": "Bearer rs_t_unknown"},
        )

    assert response.status_code == 403
    assert database.acquisitions == 0
    assert database.identity_acquisitions == 1


def test_the_static_key_is_ignored_in_local_mode(local_app) -> None:
    """The operator key is not a fallback: it is refused like any other string."""
    app, database = local_app
    with _client(app) as client:
        response = client.get(
            "/api/v1/latest-run", params={"repository": "acme/demo"}, headers=AUTH
        )

    assert response.status_code == 403
    assert database.acquisitions == 0
    assert database.identity_acquisitions == 1


def test_a_valid_access_token_passes_and_then_opens_the_tracker_scope(local_app) -> None:
    app, database = local_app
    with _client(app) as client:
        response = client.get(
            "/api/v1/latest-run",
            params={"repository": "acme/demo"},
            headers={"Authorization": "Bearer rs_t_good"},
        )

    assert response.status_code not in (401, 403)
    assert database.identity_acquisitions == 1
    assert database.acquisitions == 1


def test_the_session_cookie_is_a_rest_credential_in_local_mode(local_app) -> None:
    app, database = local_app
    with _client(app) as client:
        client.cookies.set("RHOSOCIAL_SESSION", "rs_s_good")
        response = client.get("/api/v1/latest-run", params={"repository": "acme/demo"})

    assert response.status_code not in (401, 403)
    assert database.identity_acquisitions == 1
    assert database.acquisitions == 1


def test_a_local_deployment_without_the_adapter_refuses_instead_of_falling_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GHAT_IDENTITY_MODE", "local")
    monkeypatch.delenv("GHAT_OAUTH_ISSUER", raising=False)
    monkeypatch.setenv("GHAT_API_KEY", API_KEY)
    get_settings.cache_clear()
    container = Container.build(database=CountingDatabase(), client=FakeGithub())  # type: ignore[arg-type]
    container.local_identity = None
    app = create_app(container)

    with _client(app) as client:
        response = client.get(
            "/api/v1/latest-run", params={"repository": "acme/demo"}, headers=AUTH
        )

    assert response.status_code == 503
