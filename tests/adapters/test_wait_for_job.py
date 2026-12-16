# tests/adapters/test_wait_for_job.py
"""``wait_for_job``'s payload: one job's verdict, or the current roster.

The flow itself lives in ``QueryController`` and is tested there. This file pins
what the model sees: the selected job's identity and timings, a timeout that is
an answer rather than an error, the cursor, and the error envelope when no job
matches. The controller seam is faked -- exactly the method the Action calls.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from agentplane_support import register_tools

from rhosocial.github_actions_tracker.adapters.mcp.result import MCPToolError
from rhosocial.github_actions_tracker.adapters.mcp.tools import query as query_tools
from rhosocial.github_actions_tracker.core.exceptions import JobNotFoundError
from rhosocial.github_actions_tracker.views import (
    DurationSample,
    JobRecord,
    JobWaitView,
)

NOW = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
SAMPLE = DurationSample(samples=4, p50_seconds=90.0, p90_seconds=180.0)


class _Recorder:
    def __init__(self) -> None:
        self.registered: dict[str, Any] = {}

    def tool(self, *, name: str, **_: object):
        def decorate(function):
            self.registered[name] = function
            return function

        return decorate


class _Query:
    """The one method the tool forwards to, plus the run's owner lookup."""

    def __init__(self, view: Any = None, *, error: Exception | None = None) -> None:
        self.view = view
        self.error = error
        self.calls: list[dict[str, Any]] = []
        self.run_owner_calls: list[int] = []

    async def wait_for_job(self, repository: str, run_id: int, **kwargs: Any) -> Any:
        self.calls.append({"repository": repository, "run_id": run_id, **kwargs})
        if self.error is not None:
            raise self.error
        return self.view

    async def repository_name_of_run(self, run_id: int) -> str:
        self.run_owner_calls.append(run_id)
        return "acme/demo"


def _tools(query: Any) -> dict[str, Any]:
    recorder = _Recorder()
    register_tools(recorder, SimpleNamespace(query=query))
    return recorder.registered


def _job(
    job_id: int = 900,
    *,
    name: str = "test (py3.12)",
    status: str = "completed",
    conclusion: str | None = "success",
) -> JobRecord:
    failed = (conclusion or "").lower() in {"failure", "cancelled", "timed_out"}
    return JobRecord(
        job_id=job_id,
        run_id=500,
        name=name,
        status=status,
        conclusion=conclusion,
        started_at=NOW,
        completed_at=NOW if status == "completed" else None,
        failed=failed,
    )


def _view(**overrides: Any) -> JobWaitView:
    jobs = overrides.pop(
        "jobs",
        [
            _job(900, name="test (py3.11)", conclusion="failure"),
            _job(901, name="test (py3.12)", status="in_progress", conclusion=None),
        ],
    )
    values: dict[str, Any] = {
        "run_id": 500,
        "run_status": "in_progress",
        "attempt": 2,
        "job": jobs[0] if jobs else None,
        "jobs": jobs,
        "jobs_in_run": 2,
        "jobs_finished": 1,
        "jobs_failed": 1,
        "completed": True,
    }
    values.update(overrides)
    return JobWaitView(**values)


def test_a_failed_job_is_returned_with_its_timings_and_cursor() -> None:
    query = _Query(_view())

    payload = asyncio.run(_tools(query)["wait_for_job"](run_id=500))

    assert payload["job_id"] == 900
    assert payload["job_name"] == "test (py3.11)"
    assert payload["status"] == "completed"
    assert payload["conclusion"] == "failure"
    assert payload["failed"] is True
    assert payload["attempt"] == 2
    assert payload["completed"] is True
    assert payload["timed_out"] is False
    assert payload["exhausted"] is False
    assert payload["cursor"] == 900
    assert payload["timings"]["started_at"] == NOW.isoformat()
    assert payload["timings"]["duration_seconds"] == 0.0
    assert payload["jobs_seen"] == 2
    assert payload["jobs_finished"] == 1
    assert payload["jobs_failed"] == 1
    assert payload["observed"] is None
    assert payload["untrusted"] is True
    assert "get_job(job_id=900)" in payload["hint"]
    # The run's owner was looked up because the caller omitted the repository.
    assert query.run_owner_calls == [500]
    assert query.calls[0]["repository"] == "acme/demo"


def test_a_timeout_is_an_answer_with_a_measured_budget() -> None:
    query = _Query(
        _view(
            job=None,
            completed=False,
            timed_out=True,
            jobs=[
                _job(900, name="test (py3.11)", status="in_progress", conclusion=None),
                _job(901, name="test (py3.12)", status="queued", conclusion=None),
            ],
            jobs_finished=0,
            jobs_failed=0,
            duration_sample=SAMPLE,
        )
    )

    payload = asyncio.run(_tools(query)["wait_for_job"](run_id=500, timeout_seconds=30))

    assert payload["completed"] is False
    assert payload["timed_out"] is True
    assert "job_id" not in payload
    assert payload["observed"] == {"samples": 4, "p50_seconds": 90.0, "p90_seconds": 180.0}
    assert payload["suggested_timeout_seconds"] == 180
    assert [job["status"] for job in payload["jobs"]] == ["in_progress", "queued"]
    assert "call wait_for_job again" in payload["hint"]
    assert "p90 180s" in payload["hint"]


def test_a_fresh_workflow_gets_no_invented_budget() -> None:
    query = _Query(_view(job=None, completed=False, timed_out=True, duration_sample=None))

    payload = asyncio.run(_tools(query)["wait_for_job"](run_id=500))

    assert payload["observed"] is None
    assert payload["suggested_timeout_seconds"] is None
    assert "No finished run" in payload["hint"]


def test_the_suggestion_is_capped_and_says_so() -> None:
    huge = DurationSample(samples=3, p50_seconds=900.0, p90_seconds=3_600.0)
    query = _Query(_view(job=None, completed=False, timed_out=True, duration_sample=huge))

    payload = asyncio.run(_tools(query)["wait_for_job"](run_id=500))

    assert payload["suggested_timeout_seconds"] == query_tools.MAX_WAIT_SECONDS
    assert "more than one wait" in payload["hint"]


def test_an_exhausted_cursor_is_not_a_timeout() -> None:
    query = _Query(_view(job=None, jobs=[], completed=False, exhausted=True))

    payload = asyncio.run(_tools(query)["wait_for_job"](run_id=500, from_job_id=901))

    assert payload["completed"] is False
    assert payload["timed_out"] is False
    assert payload["exhausted"] is True
    assert "from_job_id=901" in payload["hint"]
    assert "end of the roster" in payload["hint"]


def test_no_matching_job_raises_a_shaped_error() -> None:
    query = _Query(error=JobNotFoundError("Run 500 has no job 999 in its current attempt."))

    with pytest.raises(MCPToolError) as caught:
        asyncio.run(_tools(query)["wait_for_job"](run_id=500, job_id=999))

    error = caught.value.payload["error"]
    assert error["code"] == "job_not_found"
    assert "current attempt" in error["hint"]


def test_the_wait_is_bounded_by_the_deployment_limit() -> None:
    query = _Query(_view())

    asyncio.run(_tools(query)["wait_for_job"](run_id=500, timeout_seconds=9_999))

    assert query.calls[0]["timeout"] == query_tools.MAX_WAIT_SECONDS
