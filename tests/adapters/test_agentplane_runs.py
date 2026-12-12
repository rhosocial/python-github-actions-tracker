# tests/adapters/test_agentplane_runs.py
"""A1.3 slice 14: the runs REST group on the agentplane shell."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from rhosocial.github_actions_tracker.adapters.mcp.scopes import SCOPES
from rhosocial.github_actions_tracker.adapters.rest.routes import runs as runs_routes
from rhosocial.github_actions_tracker.agentplane_app import build_rest_application

API_KEY = "test-api-key"
AUTH = {"Authorization": f"Bearer {API_KEY}"}
NOW = datetime(2026, 12, 13, tzinfo=timezone.utc)


class _Authorization:
    def verify_bearer(self, token: str) -> bool:
        return token == API_KEY


def _run() -> SimpleNamespace:
    return SimpleNamespace(
        run_id=7,
        run_number=3,
        attempt=1,
        is_latest=True,
        attempts_total=1,
        attempts_cached=1,
        cache_state="complete",
        status="completed",
        conclusion="success",
        branch="main",
        workflow_name="CI",
        workflow_path=".github/workflows/ci.yml",
        commit_sha="abc",
        commit_message="msg",
        commit_author="alice",
        commit_time=NOW,
        display_title="CI #3",
        head_repo="acme/demo",
        base_ref="main",
        pr_number=1,
        actor="alice",
        event="push",
        created_at=NOW,
        started_at=NOW,
        completed_at=NOW,
        stored_at=NOW,
        html_url="https://example.invalid/run/7",
        duration_seconds=12,
        timings=SimpleNamespace(job_span_seconds=10, queue_seconds=1, succeeded_job_span_seconds=9),
        jobs=[SimpleNamespace(job_id=8, name="test", status="completed", conclusion="success")],
    )


def _failures_view() -> SimpleNamespace:
    return SimpleNamespace(
        run_id=7,
        jobs_failed=1,
        groups=[
            SimpleNamespace(
                content="boom",
                occurrences=[
                    SimpleNamespace(
                        job_id=8, job_name="test", step=2, step_name="run", conclusion="failure"
                    )
                ],
            )
        ],
        steps_without_logs=[],
        jobs_without_failed_steps=[],
    )


def _refresh_view() -> SimpleNamespace:
    return SimpleNamespace(
        run_id=7,
        run_number=3,
        previous_status="in_progress",
        status="completed",
        conclusion="success",
        created=False,
        changed=True,
        jobs_synced=2,
        steps_synced=5,
        html_url="https://example.invalid/run/7",
    )


class _Query:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def list_runs(self, **kwargs):
        self.calls.append(("list", kwargs))
        return [_run()]

    async def get_run_status(self, **kwargs):
        self.calls.append(("get", kwargs))
        return _run()

    async def get_run_failed_logs(self, **kwargs):
        self.calls.append(("failed_logs", kwargs))
        return _failures_view()

    async def refresh_run(self, **kwargs):
        self.calls.append(("refresh", kwargs))
        return _refresh_view()


class _Trigger:
    async def rerun_workflow(self, **kwargs):
        return SimpleNamespace(
            run_id=kwargs["run_id"],
            status="queued",
            message="re-run requested",
            html_url="https://example.invalid/run/7",
            attempt=2,
            previous_attempt=1,
            reran_jobs=[("test", "failure")],
        )


class _Repository:
    async def pull_request_runs(self, *, repository: str, number: int):
        return [_run()]


def _services() -> tuple[_Query, _Trigger, _Repository]:
    return _Query(), _Trigger(), _Repository()


def _legacy_client(query, trigger, repository) -> TestClient:
    app = FastAPI()
    app.state.container = SimpleNamespace(query=query, trigger=trigger, repository=repository)
    app.include_router(runs_routes.router, prefix="/api/v1")
    return TestClient(app)


def _migrated_client(query, trigger, repository) -> TestClient:
    container = SimpleNamespace(
        query=query,
        trigger=trigger,
        repository=repository,
        token=SimpleNamespace(),
        workflow=SimpleNamespace(),
        authorization=_Authorization(),
    )
    app = FastAPI()
    build_rest_application(container, scopes=SCOPES).mount_rest(app)
    return TestClient(app)


def _compare(path: str, *, method: str = "get", body=None) -> None:
    query, trigger, repository = _services()
    legacy_app = _legacy_client(query, trigger, repository)
    migrated_app = _migrated_client(query, trigger, repository)
    if body is None:
        legacy = getattr(legacy_app, method)(path)
        migrated = getattr(migrated_app, method)(path, headers=AUTH)
    else:
        legacy = getattr(legacy_app, method)(path, json=body)
        migrated = getattr(migrated_app, method)(path, json=body, headers=AUTH)
    assert legacy.status_code == migrated.status_code
    assert legacy.json() == migrated.json()


def test_list_runs_matches() -> None:
    _compare("/api/v1/runs?repository=acme/demo&per_page=5&page=2")


def test_get_run_matches() -> None:
    _compare("/api/v1/runs/7?repository=acme/demo&attempt=1")


def test_failed_logs_matches() -> None:
    _compare("/api/v1/runs/7/failed-logs?repository=acme/demo")


def test_rerun_matches() -> None:
    _compare("/api/v1/runs/7/rerun?repository=acme/demo&failed_only=true", method="post")


def test_refresh_matches() -> None:
    _compare("/api/v1/runs/7/refresh?repository=acme/demo", method="post")


def test_pull_request_runs_matches() -> None:
    _compare("/api/v1/pull-request-runs?repository=acme/demo&number=1")


def test_missing_api_key_is_refused() -> None:
    query, trigger, repository = _services()
    response = _migrated_client(query, trigger, repository).get("/api/v1/runs?repository=a/b")
    assert response.status_code == 401
