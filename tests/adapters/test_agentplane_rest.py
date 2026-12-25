# tests/adapters/test_agentplane_rest.py
"""A1.3 slice 4: one REST route through the agentplane shell.

The old FastAPI route and the new agentplane-mounted route answer the same
request from the same tracker container. The assertion is equivalence of the
wire payload, not a re-implementation: the action calls ``QueryController`` and
the same response projection the legacy route uses.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from agentplane_support import LOCAL_TOKEN, AcceptingLocalIdentity
from conftest import FakeGithub, bound_schema
from fastapi import FastAPI
from fastapi.testclient import TestClient
from rhosocial.agentplane.features.async_.access import AsyncAccessFeature
from rhosocial.agentplane.surfaces.async_ import AsyncSurface

from rhosocial.github_actions_tracker.adapters.mcp.scopes import SCOPES
from rhosocial.github_actions_tracker.adapters.rest.app import create_app
from rhosocial.github_actions_tracker.agentplane_app import (
    LocalTokenResolver,
    build_rest_application,
)
from rhosocial.github_actions_tracker.container import Container
from rhosocial.github_actions_tracker.credentials import AsyncPatCredential
from rhosocial.github_actions_tracker.models import AsyncRepository
from rhosocial.github_actions_tracker.models.binding import AsyncRepositoryBinding

AUTH = {"Authorization": f"Bearer {LOCAL_TOKEN}"}
PATH = "/api/v1/latest-run"


@pytest.fixture(autouse=True)
async def _ensure_test_database(pg_database):
    """``bound_schema`` binds to ``ghat_test``; the session fixture creates it."""
    return pg_database


@asynccontextmanager
async def _test_lifespan(app: FastAPI) -> AsyncIterator[None]:
    del app  # the production lifespan uses it for the connection pool
    async with bound_schema():
        credential = AsyncPatCredential(name="laptop", token="ghp_test_token", is_active=True)
        await credential.save()
        repo = AsyncRepository(
            github_repo_id=99,
            full_name="acme/demo",
            owner="acme",
            name="demo",
            is_private=True,
            default_branch="main",
        )
        await repo.save()
        await AsyncRepositoryBinding.bind(repo.id or 0, "pat", credential.id or 0)
        yield


def _legacy_app(monkeypatch, fake_client: FakeGithub) -> FastAPI:
    app = create_app(Container.build(client=fake_client, local_identity=AcceptingLocalIdentity()))
    app.router.lifespan_context = _test_lifespan
    return app


def _agentplane_app(monkeypatch, fake_client: FakeGithub) -> FastAPI:
    app = FastAPI()
    build_rest_application(
        Container.build(client=fake_client, local_identity=AcceptingLocalIdentity()),
        scopes=SCOPES,
    ).mount_rest(app)
    app.router.lifespan_context = _test_lifespan
    return app


def test_latest_run_payload_is_identical(monkeypatch, fake_client: FakeGithub) -> None:
    with TestClient(_legacy_app(monkeypatch, fake_client)) as client:
        legacy = client.get(PATH, params={"repository": "acme/demo"}, headers=AUTH)
    with TestClient(_agentplane_app(monkeypatch, fake_client)) as client:
        migrated = client.get(PATH, params={"repository": "acme/demo"}, headers=AUTH)

    assert legacy.status_code == migrated.status_code == 200
    # ``stored_at`` is the local insert time of each app's own lifespan seed,
    # so it differs by milliseconds between the two runs; every other field is
    # the projection under test.
    legacy_body = {key: value for key, value in legacy.json().items() if key != "stored_at"}
    migrated_body = {key: value for key, value in migrated.json().items() if key != "stored_at"}
    assert legacy_body == migrated_body


def test_no_credential_is_401(monkeypatch, fake_client: FakeGithub) -> None:
    app = _agentplane_app(monkeypatch, fake_client)
    with TestClient(app) as client:
        response = client.get(PATH, params={"repository": "acme/demo"})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"


def test_missing_repository_is_422(monkeypatch, fake_client: FakeGithub) -> None:
    app = _agentplane_app(monkeypatch, fake_client)
    with TestClient(app) as client:
        response = client.get(PATH, headers=AUTH)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_resolver_uses_the_standalone_identity() -> None:
    import asyncio

    local = AcceptingLocalIdentity()

    async def run() -> None:
        resolver = LocalTokenResolver(local)
        principal = await resolver.resolve(LOCAL_TOKEN)
        assert principal is not None
        assert principal.subject == "1"
        assert principal.scopes == frozenset(SCOPES)
        assert await resolver.resolve("wrong") is None
        assert await resolver.resolve(None) is None

    asyncio.run(run())


def test_surface_carries_the_access_feature() -> None:
    from types import SimpleNamespace

    container = SimpleNamespace(
        query=object(),
        workflow=SimpleNamespace(),
        token=SimpleNamespace(),
        repository=SimpleNamespace(),
        trigger=SimpleNamespace(),
        local_identity=AcceptingLocalIdentity(),
    )
    application = build_rest_application(container, scopes=SCOPES)
    surface = application.surfaces["rest"]
    assert isinstance(surface, AsyncSurface)
    assert any(isinstance(feature, AsyncAccessFeature) for feature in surface.features)
