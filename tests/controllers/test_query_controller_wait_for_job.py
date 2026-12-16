# tests/controllers/test_query_controller_wait_for_job.py
"""``QueryController.wait_for_job``: the first verdict of a matrix, bounded.

A matrix's jobs end independently, so the wait is on a roster, not a run. The
tests pin the two choices this flow makes:

* which job wins -- roster order, with a failure preferred when it is already
  terminal at the same read, never a delay waiting for one;
* what a timeout means -- the current states plus a measured budget, not an
  error.

The transport is faked; the adopt path, the job cascade and the read path are
real.
"""

from __future__ import annotations

import pytest
from conftest import FakeGithub

from rhosocial.github_actions_tracker.controllers import RunData
from rhosocial.github_actions_tracker.controllers.query import QueryController
from rhosocial.github_actions_tracker.controllers.run import RunController
from rhosocial.github_actions_tracker.core.exceptions import (
    JobNotFoundError,
    RepositoryNotFoundError,
    RunNotFoundError,
    ValidationError,
)
from rhosocial.github_actions_tracker.models import AsyncRepository, AsyncWorkflow
from rhosocial.github_actions_tracker.services.github import GithubRepositories, GithubRuns

REPO = "acme/demo"
RUN_ID = 500
WORKFLOW_PATH = ".github/workflows/ci.yml"


async def _tracked(full_name: str = REPO) -> AsyncRepository:
    owner, name = full_name.split("/", 1)
    repo = AsyncRepository(
        github_repo_id=hash(full_name) % 100_000,
        full_name=full_name,
        owner=owner,
        name=name,
    )
    await repo.save()
    await AsyncWorkflow(
        repository_id=repo.id or 0,
        workflow_id=7,
        name="CI",
        path=WORKFLOW_PATH,
    ).save()
    return repo


def _service(fake: FakeGithub) -> QueryController:
    runs = GithubRuns(fake)
    store = RunData()
    return QueryController(
        readers=runs,
        repositories=GithubRepositories(fake),
        runs=RunController(runs=runs, runs_data=store),
        runs_data=store,
    )


def _run(*, status: str = "completed", conclusion: str | None = "failure") -> dict:
    return {
        "id": RUN_ID,
        "run_number": 1,
        "run_attempt": 1,
        "event": "push",
        "status": status,
        "conclusion": conclusion if status == "completed" else None,
        "head_branch": "main",
        "head_sha": "abc",
        "run_started_at": "2026-12-16T10:00:00Z",
        "completed_at": "2026-12-16T10:05:00Z" if status == "completed" else None,
        "workflow_id": 7,
        "path": WORKFLOW_PATH,
        "name": "CI",
    }


def _job(
    job_id: int,
    name: str,
    *,
    status: str = "completed",
    conclusion: str | None = "success",
) -> dict:
    return {
        "id": job_id,
        "run_id": RUN_ID,
        "run_attempt": 1,
        "name": name,
        "status": status,
        "conclusion": conclusion if status == "completed" else None,
        "runner_name": "ubuntu-latest",
        "started_at": "2026-12-16T10:00:00Z",
        "completed_at": "2026-12-16T10:02:00Z" if status == "completed" else None,
        "steps": [],
    }


def _matrix() -> FakeGithub:
    return FakeGithub(
        runs=[_run()],
        jobs=[
            _job(900, "test (py3.11)"),
            _job(901, "test (py3.12)", conclusion="failure"),
            _job(902, "lint"),
        ],
    )


class TestSelection:
    async def test_a_failed_job_wins_over_an_earlier_green_one(self, bound) -> None:
        await _tracked()

        view = await _service(_matrix()).wait_for_job(REPO, RUN_ID)

        assert view.completed is True
        assert view.timed_out is False
        assert view.job is not None
        assert view.job.job_id == 901
        assert view.job.failed is True
        assert view.attempt == 1
        assert (view.jobs_in_run, len(view.jobs), view.jobs_finished, view.jobs_failed) == (
            3,
            3,
            3,
            1,
        )

    async def test_failed_first_false_returns_the_first_terminal_job(self, bound) -> None:
        await _tracked()

        view = await _service(_matrix()).wait_for_job(REPO, RUN_ID, failed_first=False)

        assert view.job is not None
        assert view.job.job_id == 900
        assert view.job.failed is False

    async def test_a_name_prefix_watches_one_matrix_leg(self, bound) -> None:
        await _tracked()

        view = await _service(_matrix()).wait_for_job(REPO, RUN_ID, job_name_prefix="test (py3.12)")

        assert view.job is not None
        assert view.job.job_id == 901
        assert [job.job_id for job in view.jobs] == [901]
        assert view.jobs_in_run == 3

    async def test_an_explicit_job_ignores_the_cursor(self, bound) -> None:
        await _tracked()

        view = await _service(_matrix()).wait_for_job(REPO, RUN_ID, job_id=900, from_job_id=901)

        assert view.job is not None
        assert view.job.job_id == 900

    async def test_the_cursor_moves_past_handled_jobs(self, bound) -> None:
        await _tracked()

        view = await _service(_matrix()).wait_for_job(
            REPO, RUN_ID, from_job_id=900, failed_first=False
        )

        assert view.job is not None
        assert view.job.job_id == 901
        assert [job.job_id for job in view.jobs] == [901, 902]

    async def test_a_cursor_at_the_end_is_exhausted_not_a_timeout(self, bound) -> None:
        await _tracked()

        view = await _service(_matrix()).wait_for_job(REPO, RUN_ID, from_job_id=902)

        assert view.completed is False
        assert view.timed_out is False
        assert view.exhausted is True
        assert view.jobs == []


class TestWaiting:
    async def test_a_running_job_ends_the_wait_with_its_current_states(self, bound) -> None:
        await _tracked()
        fake = FakeGithub(
            runs=[_run(status="in_progress", conclusion=None)],
            jobs=[
                _job(900, "test (py3.11)", status="in_progress", conclusion=None),
                _job(901, "test (py3.12)", status="queued", conclusion=None),
            ],
        )

        view = await _service(fake).wait_for_job(REPO, RUN_ID, timeout=0.05, poll_interval=0.01)

        assert view.completed is False
        assert view.timed_out is True
        assert view.job is None
        assert [job.status for job in view.jobs] == ["in_progress", "queued"]
        assert view.duration_sample is None
        assert fake.jobs_calls, "every round read the roster"


class TestErrors:
    async def test_an_untracked_repository_is_refused(self, bound) -> None:
        with pytest.raises(RepositoryNotFoundError):
            await _service(FakeGithub()).wait_for_job("nobody/nothing", RUN_ID)

    async def test_an_unknown_run_is_run_not_found(self, bound) -> None:
        await _tracked()

        with pytest.raises(RunNotFoundError):
            await _service(FakeGithub()).wait_for_job(REPO, 999)

    async def test_a_prefix_with_no_match_is_a_job_not_found(self, bound) -> None:
        await _tracked()

        with pytest.raises(JobNotFoundError):
            await _service(_matrix()).wait_for_job(REPO, RUN_ID, job_name_prefix="deploy")

    async def test_an_absent_job_id_is_a_job_not_found(self, bound) -> None:
        await _tracked()

        with pytest.raises(JobNotFoundError):
            await _service(_matrix()).wait_for_job(REPO, RUN_ID, job_id=999)

    async def test_both_selectors_are_refused_before_any_read(self, bound) -> None:
        with pytest.raises(ValidationError):
            await _service(FakeGithub()).wait_for_job(
                REPO, RUN_ID, job_id=900, job_name_prefix="test"
            )
