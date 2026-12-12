# tests/adapters/test_agentplane_tokens.py
"""A1.3 slice 11: the tokens REST group on the agentplane shell.

Same fake credential service behind the old router and the new ActionSpecs;
the assertion is wire equivalence, including the 204 delete.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from rhosocial.github_actions_tracker.adapters.mcp.scopes import SCOPES
from rhosocial.github_actions_tracker.adapters.rest.routes import tokens
from rhosocial.github_actions_tracker.agentplane_app import build_rest_application

API_KEY = "test-api-key"
AUTH = {"Authorization": f"Bearer {API_KEY}"}
NOW = datetime(2026, 12, 13, tzinfo=timezone.utc)


class _Authorization:
    def verify_bearer(self, token: str) -> bool:
        return token == API_KEY


class _TokenService:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def list_tokens(self):
        return [
            {
                "id": 1,
                "token_name": "laptop",
                "scope": "pat",
                "is_active": True,
                "expires_at": None,
                "created_at": NOW,
                "updated_at": NOW,
            }
        ]

    async def add_token(self, *, name: str, token: str):
        self.calls.append(("add", name))
        return SimpleNamespace(
            id=2,
            name=name,
            scope="pat",
            is_active=True,
            expires_at=None,
            created_at=NOW,
            updated_at=NOW,
        )

    async def verify_token(self, *, name: str):
        self.calls.append(("verify", name))
        return {"name": name, "valid": True}

    async def rotate_token(self, *, name: str, token: str, expires_at=None):
        self.calls.append(("rotate", name))
        return SimpleNamespace(
            id=1,
            name=name,
            scope="pat",
            is_active=True,
            expires_at=expires_at,
            created_at=NOW,
            updated_at=NOW,
        )

    async def delete_token(self, *, name: str) -> None:
        self.calls.append(("delete", name))


def _legacy_client(service: _TokenService) -> TestClient:
    app = FastAPI()
    app.state.container = SimpleNamespace(token=service)
    app.include_router(tokens.router, prefix="/api/v1")
    return TestClient(app)


def _migrated_client(service: _TokenService) -> TestClient:
    container = SimpleNamespace(
        token=service,
        query=SimpleNamespace(),
        workflow=SimpleNamespace(),
        repository=SimpleNamespace(),
        trigger=SimpleNamespace(),
        authorization=_Authorization(),
    )
    app = FastAPI()
    build_rest_application(container, scopes=SCOPES).mount_rest(app)
    return TestClient(app)


def test_list_tokens_matches() -> None:
    service = _TokenService()
    legacy = _legacy_client(service).get("/api/v1/tokens")
    migrated = _migrated_client(service).get("/api/v1/tokens", headers=AUTH)
    assert legacy.status_code == migrated.status_code == 200
    assert legacy.json() == migrated.json()
    assert "token" not in migrated.json()[0] or migrated.json()[0].get("token") is None


def test_add_token_matches() -> None:
    service = _TokenService()
    body = {"name": "laptop2", "token": "ghp_secret"}
    legacy = _legacy_client(service).post("/api/v1/tokens", json=body)
    migrated = _migrated_client(service).post("/api/v1/tokens", json=body, headers=AUTH)
    assert legacy.status_code == migrated.status_code == 201
    assert legacy.json() == migrated.json()
    assert migrated.json()["token_name"] == "laptop2"
    assert "ghp_secret" not in migrated.text
    assert service.calls == [("add", "laptop2"), ("add", "laptop2")]


def test_verify_token_matches() -> None:
    service = _TokenService()
    legacy = _legacy_client(service).post("/api/v1/tokens/laptop/verify")
    migrated = _migrated_client(service).post("/api/v1/tokens/laptop/verify", headers=AUTH)
    assert legacy.status_code == migrated.status_code == 200
    assert legacy.json() == migrated.json()


def test_rotate_token_matches() -> None:
    service = _TokenService()
    body = {"token": "ghp_new"}
    legacy = _legacy_client(service).patch("/api/v1/tokens/laptop", json=body)
    migrated = _migrated_client(service).patch("/api/v1/tokens/laptop", json=body, headers=AUTH)
    assert legacy.status_code == migrated.status_code == 200
    assert legacy.json() == migrated.json()


def test_delete_token_is_204() -> None:
    service = _TokenService()
    legacy = _legacy_client(service).delete("/api/v1/tokens/laptop")
    migrated = _migrated_client(service).delete("/api/v1/tokens/laptop", headers=AUTH)
    assert legacy.status_code == migrated.status_code == 204
    assert migrated.content == b""
    assert service.calls == [("delete", "laptop"), ("delete", "laptop")]


def test_missing_api_key_is_refused() -> None:
    service = _TokenService()
    response = _migrated_client(service).get("/api/v1/tokens")
    assert response.status_code == 401
