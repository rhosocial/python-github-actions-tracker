# tests/adapters/test_agentplane_workflows.py
"""A1.3 slice 10: the workflows REST group on the agentplane shell.

Old router and new ActionSpecs answer the same requests from the same fake
service; the assertion is wire equivalence (status + JSON).
"""

from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from rhosocial.github_actions_tracker.adapters.mcp.scopes import SCOPES
from rhosocial.github_actions_tracker.adapters.rest.routes import workflows
from rhosocial.github_actions_tracker.agentplane_app import build_rest_application

API_KEY = "test-api-key"
AUTH = {"Authorization": f"Bearer {API_KEY}"}


class _Authorization:
    def verify_bearer(self, token: str) -> bool:
        return token == API_KEY


class _WorkflowService:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def list_workflows(self, *, repository: str):
        self.calls.append(("list", repository))
        return [
            SimpleNamespace(
                id=1,
                workflow_id=2,
                name="CI",
                path=".github/workflows/ci.yml",
                state="active",
            )
        ]

    async def get_workflow(self, *, repository: str, workflow: str):
        self.calls.append(("get", repository, workflow))
        return SimpleNamespace(
            id=1,
            workflow_id=int(workflow),
            name="CI",
            path=".github/workflows/ci.yml",
            state="active",
        )

    async def trigger_workflow(
        self, *, repository, workflow, ref, inputs=None, if_absent=False, commit_sha=None
    ):
        self.calls.append(("trigger", repository, workflow, ref, if_absent, commit_sha))
        return SimpleNamespace(
            run_id=9,
            status="queued",
            message="dispatched",
            html_url="https://example.invalid/run/9",
            conclusion=None,
            attempt=1,
            dispatched=True,
        )


def _legacy_client(service: _WorkflowService) -> TestClient:
    app = FastAPI()
    app.state.container = SimpleNamespace(workflow=service)
    app.include_router(workflows.router, prefix="/api/v1")
    return TestClient(app)


def _migrated_client(service: _WorkflowService) -> TestClient:
    container = SimpleNamespace(
        workflow=service,
        query=SimpleNamespace(),
        token=SimpleNamespace(),
        repository=SimpleNamespace(),
        trigger=SimpleNamespace(),
        authorization=_Authorization(),
    )
    app = FastAPI()
    build_rest_application(container, scopes=SCOPES).mount_rest(app)
    return TestClient(app)


def _both(service: _WorkflowService, path: str, *, method: str = "get", body=None):
    legacy = (
        getattr(_legacy_client(service), method)(path, json=body)
        if body is not None
        else getattr(_legacy_client(service), method)(path)
    )
    migrated = (
        getattr(_migrated_client(service), method)(path, json=body, headers=AUTH)
        if body is not None
        else getattr(_migrated_client(service), method)(path, headers=AUTH)
    )
    return legacy, migrated


def test_list_workflows_matches() -> None:
    service = _WorkflowService()
    legacy, migrated = _both(service, "/api/v1/workflows?repository=acme/demo")
    assert legacy.status_code == migrated.status_code == 200
    assert legacy.json() == migrated.json()
    assert service.calls[0] == ("list", "acme/demo")


def test_get_workflow_matches() -> None:
    service = _WorkflowService()
    legacy, migrated = _both(service, "/api/v1/workflows/2?repository=acme/demo")
    assert legacy.status_code == migrated.status_code == 200
    assert legacy.json() == migrated.json()
    assert service.calls[0] == ("get", "acme/demo", "2")


def test_trigger_workflow_matches() -> None:
    service = _WorkflowService()
    body = {"repository": "acme/demo", "ref": "main", "if_absent": True, "commit_sha": "abc"}
    legacy, migrated = _both(service, "/api/v1/workflows/2/trigger", method="post", body=body)
    assert legacy.status_code == migrated.status_code == 202
    assert legacy.json() == migrated.json()
    assert service.calls[-1] == ("trigger", "acme/demo", "2", "main", True, "abc")


def test_missing_api_key_is_refused() -> None:
    service = _WorkflowService()
    response = _migrated_client(service).get("/api/v1/workflows?repository=acme/demo")
    assert response.status_code == 401


def test_unknown_workflow_is_404() -> None:
    class _Missing(_WorkflowService):
        async def get_workflow(self, *, repository: str, workflow: str):
            raise KeyError(workflow)

    response = _migrated_client(_Missing()).get(
        "/api/v1/workflows/99?repository=acme/demo", headers=AUTH
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
