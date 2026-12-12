# tests/adapters/test_agentplane_jobs.py
"""A1.3 slice 12: the jobs REST group on the agentplane shell.

Old router and new ActionSpecs behind the same fake query service; wire
equivalence is the assertion.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from rhosocial.github_actions_tracker.adapters.mcp.scopes import SCOPES
from rhosocial.github_actions_tracker.adapters.rest.routes import jobs
from rhosocial.github_actions_tracker.agentplane_app import build_rest_application

API_KEY = "test-api-key"
AUTH = {"Authorization": f"Bearer {API_KEY}"}
NOW = datetime(2026, 12, 13, tzinfo=timezone.utc)


class _Authorization:
    def verify_bearer(self, token: str) -> bool:
        return token == API_KEY


def _job() -> SimpleNamespace:
    return SimpleNamespace(
        job_id=8,
        run_id=7,
        name="test",
        status="completed",
        conclusion="success",
        runner_name="ubuntu-latest",
        started_at=NOW,
        completed_at=NOW,
        duration_seconds=12,
        steps=[
            SimpleNamespace(
                step_id=1,
                number=1,
                name="checkout",
                status="completed",
                conclusion="success",
                started_at=NOW,
                completed_at=NOW,
                duration_seconds=1,
                has_log=True,
                log_lines=10,
            )
        ],
    )


def _logs() -> SimpleNamespace:
    return SimpleNamespace(
        job_id=8,
        job_name="test",
        log_content="line one\nline two\n",
        source="job",
        sections=[
            SimpleNamespace(
                number=1,
                name="checkout",
                conclusion="success",
                content="line one\n",
                line_count=1,
            )
        ],
        steps_without_logs=[2],
        reason=None,
    )


class _QueryService:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def get_run_jobs(self, *, repository: str, run_id: int):
        self.calls.append(("run_jobs", repository, run_id))
        return [_job()]

    async def get_job_detail(self, *, repository: str, job_id: int):
        self.calls.append(("detail", repository, job_id))
        return _job()

    async def get_job_logs(
        self, *, repository, job_id, tail=None, step=None, failed_steps_only=False
    ):
        self.calls.append(("logs", repository, job_id, tail, step, failed_steps_only))
        return _logs()


def _legacy_client(service: _QueryService) -> TestClient:
    app = FastAPI()
    app.state.container = SimpleNamespace(query=service)
    app.include_router(jobs.router, prefix="/api/v1")
    return TestClient(app)


def _migrated_client(service: _QueryService) -> TestClient:
    container = SimpleNamespace(
        query=service,
        workflow=SimpleNamespace(),
        token=SimpleNamespace(),
        repository=SimpleNamespace(),
        trigger=SimpleNamespace(),
        authorization=_Authorization(),
    )
    app = FastAPI()
    build_rest_application(container, scopes=SCOPES).mount_rest(app)
    return TestClient(app)


def test_run_jobs_matches() -> None:
    service = _QueryService()
    legacy = _legacy_client(service).get("/api/v1/runs/7/jobs?repository=acme/demo")
    migrated = _migrated_client(service).get(
        "/api/v1/runs/7/jobs?repository=acme/demo", headers=AUTH
    )
    assert legacy.status_code == migrated.status_code == 200
    assert legacy.json() == migrated.json()
    assert service.calls[0] == ("run_jobs", "acme/demo", 7)


def test_job_detail_matches() -> None:
    service = _QueryService()
    legacy = _legacy_client(service).get("/api/v1/jobs/8?repository=acme/demo")
    migrated = _migrated_client(service).get("/api/v1/jobs/8?repository=acme/demo", headers=AUTH)
    assert legacy.status_code == migrated.status_code == 200
    assert legacy.json() == migrated.json()


def test_job_logs_matches() -> None:
    service = _QueryService()
    path = "/api/v1/jobs/8/logs?repository=acme/demo&tail=5&step=1&failed_steps_only=true"
    legacy = _legacy_client(service).get(path)
    migrated = _migrated_client(service).get(path, headers=AUTH)
    assert legacy.status_code == migrated.status_code == 200
    assert legacy.json() == migrated.json()
    assert service.calls[-1] == ("logs", "acme/demo", 8, 5, 1, True)


def test_unknown_job_is_404() -> None:
    class _Missing(_QueryService):
        async def get_job_detail(self, *, repository: str, job_id: int):
            raise KeyError(job_id)

    response = _migrated_client(_Missing()).get(
        "/api/v1/jobs/99?repository=acme/demo", headers=AUTH
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
