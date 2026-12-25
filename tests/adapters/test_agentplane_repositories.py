# tests/adapters/test_agentplane_repositories.py
"""A1.3 slice 13: the repositories REST group on the agentplane shell."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from agentplane_support import AcceptingLocalIdentity
from fastapi import FastAPI
from fastapi.testclient import TestClient

from rhosocial.github_actions_tracker.adapters.mcp.scopes import SCOPES
from rhosocial.github_actions_tracker.adapters.rest.routes import repositories
from rhosocial.github_actions_tracker.agentplane_app import build_rest_application

LOCAL_TOKEN = "test-local-token"
AUTH = {"Authorization": f"Bearer {LOCAL_TOKEN}"}
NOW = datetime(2026, 12, 13, tzinfo=timezone.utc)


def _repo(repo_id: int = 1) -> SimpleNamespace:
    return SimpleNamespace(
        id=repo_id,
        full_name="acme/demo",
        owner="acme",
        name="demo",
        is_private=False,
        default_branch="main",
        created_at=NOW,
    )


class _RepositoryService:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def list_repositories(self):
        self.calls.append(("list",))
        return [_repo()]

    async def subscribe_repository(
        self, *, full_name: str, token_id: int, create_webhook: bool = False
    ):
        self.calls.append(("subscribe", full_name, token_id, create_webhook))
        return _repo(2)

    async def unsubscribe_repository(self, *, repo_id: int) -> None:
        self.calls.append(("unsubscribe", repo_id))


class _TokenService:
    async def list_tokens(self):
        return [
            {"id": 5, "token_name": "work"},
            {"id": 6, "token_name": "home"},
        ]


def _legacy_client(service: _RepositoryService) -> TestClient:
    app = FastAPI()
    app.state.container = SimpleNamespace(repository=service, token=_TokenService())
    app.include_router(repositories.router, prefix="/api/v1")
    return TestClient(app)


def _migrated_client(service: _RepositoryService) -> TestClient:
    container = SimpleNamespace(
        repository=service,
        token=_TokenService(),
        query=SimpleNamespace(),
        workflow=SimpleNamespace(),
        trigger=SimpleNamespace(),
        local_identity=AcceptingLocalIdentity(),
    )
    app = FastAPI()
    build_rest_application(container, scopes=SCOPES).mount_rest(app)
    return TestClient(app)


def test_list_repositories_matches() -> None:
    service = _RepositoryService()
    legacy = _legacy_client(service).get("/api/v1/repositories")
    migrated = _migrated_client(service).get("/api/v1/repositories", headers=AUTH)
    assert legacy.status_code == migrated.status_code == 200
    assert legacy.json() == migrated.json()


def test_subscribe_resolves_the_token_alias() -> None:
    service = _RepositoryService()
    body = {"full_name": "acme/demo", "token_name": "pat/work"}
    legacy = _legacy_client(service).post("/api/v1/repositories", json=body)
    migrated = _migrated_client(service).post("/api/v1/repositories", json=body, headers=AUTH)
    assert legacy.status_code == migrated.status_code == 201
    assert legacy.json() == migrated.json()
    assert service.calls == [
        ("subscribe", "acme/demo", 5, True),
        ("subscribe", "acme/demo", 5, True),
    ]


def test_unsubscribe_is_204() -> None:
    service = _RepositoryService()
    legacy = _legacy_client(service).delete("/api/v1/repositories/2")
    migrated = _migrated_client(service).delete("/api/v1/repositories/2", headers=AUTH)
    assert legacy.status_code == migrated.status_code == 204
    assert migrated.content == b""
    assert service.calls == [("unsubscribe", 2), ("unsubscribe", 2)]


def test_unknown_token_is_404() -> None:
    service = _RepositoryService()
    body = {"full_name": "acme/demo", "token_name": "nope"}
    response = _migrated_client(service).post("/api/v1/repositories", json=body, headers=AUTH)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
