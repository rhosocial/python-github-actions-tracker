# tests/core/test_capture_queue.py
"""The persistent capture queue: dedupe, leases, retries, cancellation, wiring.

These are the properties the in-process executor could not have, so they are
what the queue is for:

* one row per target -- a redelivery cannot queue a second download, and a row
  served in the last freshness window is not reopened;
* one claim per row even with two workers -- the claim is one statement with
  ``FOR UPDATE SKIP LOCKED``;
* a crashed worker's lease is reclaimable, and the attempt still counts;
* a failure backs off and is dropped after the attempt limit;
* ``cancel_requested`` stops a download that is already running;
* a missing repository credential is a named reason, not a silent skip;
* the delivery path only enqueues -- it never downloads;
* the row holds ids and state, never log text.

The database is the suite's PostgreSQL schema (``bound``); the concurrency test
adds a real pool so the two claims really run on two connections.
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from conftest import FakeGithub, make_archive, make_webhook_service, subscribe
from rhosocial.activerecord.backend.impl.postgres.backend import AsyncPostgresBackend
from rhosocial.activerecord.backend.impl.postgres.config import PostgresConnectionConfig
from rhosocial.activerecord.connection.pool import AsyncBackendPool, PoolConfig

from rhosocial.github_actions_tracker.config import CaptureSettings, LogSettings
from rhosocial.github_actions_tracker.controllers import (
    CaptureOutcome,
    CaptureQueueData,
    CaptureWorker,
    LogCaptureExecutor,
    RunData,
    RunLogCapture,
)
from rhosocial.github_actions_tracker.controllers.capture import ClaimedCaptureJob
from rhosocial.github_actions_tracker.database import Database
from rhosocial.github_actions_tracker.models import (
    AsyncCaptureJob,
    AsyncRepository,
    AsyncStepLog,
)
from rhosocial.github_actions_tracker.models.capture_job import (
    KIND_JOB_LOG,
    KIND_RUN_ARCHIVE,
    STATE_CANCELLED,
    STATE_DONE,
    STATE_DROPPED,
    STATE_FAILED,
    STATE_LEASED,
    STATE_PENDING,
)
from rhosocial.github_actions_tracker.services.github import GithubRuns

REPO = "acme/demo"
REPO_GH_ID = 91
RUN_ID = 900_500
JOB_ID = 700_500


# -- fixtures and helpers -----------------------------------------------------


def _settings(**overrides: object) -> CaptureSettings:
    """Queue settings with test-sized waits; the defaults would make a test slow."""
    base = CaptureSettings(
        heartbeat_seconds=0.05,
        timeout_seconds=5.0,
        freshness_seconds=900,
        max_attempts=3,
    )
    return replace(base, **overrides)


async def _repository(full_name: str = REPO) -> AsyncRepository:
    repo = AsyncRepository(
        github_repo_id=REPO_GH_ID, full_name=full_name, owner="acme", name="demo"
    )
    await repo.save()
    return repo


async def _row(kind: str = KIND_RUN_ARCHIVE, run_id: int = RUN_ID) -> AsyncCaptureJob:
    job_id = JOB_ID if kind == KIND_JOB_LOG else None
    row = await AsyncCaptureJob.for_target(kind, run_id, job_id).one()
    assert row is not None
    return row


@pytest.fixture
async def capture_pool(pg_database: dict[str, object]):
    """A real two-connection pool, so two claims can run at once."""
    pool = await AsyncBackendPool.create(
        PoolConfig(
            min_size=2,
            max_size=2,
            backend_factory=lambda: AsyncPostgresBackend(
                connection_config=PostgresConnectionConfig(**pg_database)
            ),
        )
    )
    database = Database(pool)
    try:
        yield database
    finally:
        await database.close()


class _RecordingLogs:
    """A capture flow that records whether it was asked to run."""

    def __init__(self) -> None:
        self.calls = 0

    async def ensure(self, *args: object, **kwargs: object) -> object:
        self.calls += 1
        raise AssertionError("a capture must not start without a credential")


async def _no_credential(repo: object) -> None:
    return None


async def _credential(repo: object) -> object:
    return object()


def _claimed(kind: str = KIND_RUN_ARCHIVE, repository_id: int = 1) -> ClaimedCaptureJob:
    return ClaimedCaptureJob(
        id=1,
        kind=kind,
        run_id=RUN_ID,
        job_id=JOB_ID if kind == KIND_JOB_LOG else None,
        repository_id=repository_id,
        attempts=1,
        deadline=None,
    )


# -- C2: enqueue and dedupe ----------------------------------------------------


async def test_the_same_target_is_enqueued_once(bound) -> None:
    """A redelivery of the same completion is not a second download."""
    repo = await _repository()
    queue = CaptureQueueData(settings=_settings())

    first = await queue.enqueue(KIND_RUN_ARCHIVE, RUN_ID, repository_id=repo.id or 0)
    second = await queue.enqueue(KIND_RUN_ARCHIVE, RUN_ID, repository_id=repo.id or 0)

    assert first is not None
    assert second is None
    assert await AsyncCaptureJob.query().count() == 1


async def test_a_fresh_done_row_is_skipped(bound) -> None:
    """Inside the freshness window the archive has nothing new to offer."""
    repo = await _repository()
    queue = CaptureQueueData(settings=_settings(freshness_seconds=900))
    await queue.enqueue(KIND_JOB_LOG, RUN_ID, JOB_ID, repository_id=repo.id or 0)
    owner = "test:1:abcd"
    claimed = await queue.claim(owner, lease_ttl=30, timeout=10)
    assert claimed is not None
    assert await queue.finish(claimed.id, owner) is True

    again = await queue.enqueue(KIND_JOB_LOG, RUN_ID, JOB_ID, repository_id=repo.id or 0)

    assert again is None
    assert await AsyncCaptureJob.query().count() == 1


async def test_a_stale_done_row_is_reopened_for_a_retry(bound) -> None:
    """After the window, a deliberate re-enqueue reuses the row, not a second one."""
    repo = await _repository()
    queue = CaptureQueueData(settings=_settings(freshness_seconds=900))
    await queue.enqueue(KIND_RUN_ARCHIVE, RUN_ID, repository_id=repo.id or 0)
    owner = "test:1:abcd"
    claimed = await queue.claim(owner, lease_ttl=30, timeout=10)
    assert claimed is not None
    await queue.finish(claimed.id, owner)
    await AsyncCaptureJob.query().where(AsyncCaptureJob.c.id == claimed.id).update_all(
        {"finished_at": datetime.now(timezone.utc) - timedelta(hours=1)}
    )

    reopened = await queue.enqueue(KIND_RUN_ARCHIVE, RUN_ID, repository_id=repo.id or 0)

    assert reopened == claimed.id
    row = await _row()
    assert (row.state, row.attempts, row.finished_at) == (STATE_PENDING, 0, None)
    assert await AsyncCaptureJob.query().count() == 1


async def test_an_active_row_is_not_reopened(bound) -> None:
    """A leased (or pending) target is already being handled; leave it alone."""
    repo = await _repository()
    queue = CaptureQueueData(settings=_settings())
    await queue.enqueue(KIND_RUN_ARCHIVE, RUN_ID, repository_id=repo.id or 0)
    claimed = await queue.claim("test:1:abcd", lease_ttl=30, timeout=10)
    assert claimed is not None

    assert await queue.enqueue(KIND_RUN_ARCHIVE, RUN_ID, repository_id=repo.id or 0) is None
    assert (await _row()).state == STATE_LEASED


# -- C3: claims, leases, retries ----------------------------------------------


async def test_two_workers_claim_exactly_one_row(bound, capture_pool: Database) -> None:
    """``FOR UPDATE SKIP LOCKED``: two consumers, one row, one winner."""
    repo = await _repository()
    queue = CaptureQueueData(database=capture_pool, settings=_settings())
    await queue.enqueue(KIND_RUN_ARCHIVE, RUN_ID, repository_id=repo.id or 0)

    first, second = await asyncio.gather(
        queue.claim("worker:a:1", lease_ttl=30, timeout=10),
        queue.claim("worker:b:2", lease_ttl=30, timeout=10),
    )

    claimed = [item for item in (first, second) if item is not None]
    assert len(claimed) == 1, "the same row was leased twice"


async def test_an_expired_lease_is_reclaimed_after_a_crash(bound) -> None:
    """A worker that died leaves a lease that expires; the next one takes over."""
    repo = await _repository()
    queue = CaptureQueueData(settings=_settings())
    await queue.enqueue(KIND_RUN_ARCHIVE, RUN_ID, repository_id=repo.id or 0)

    crashed = await queue.claim("worker:a:1", lease_ttl=30, timeout=10)
    assert crashed is not None and crashed.attempts == 1
    # The worker never heartbeats again: its lease runs out.
    await AsyncCaptureJob.query().where(AsyncCaptureJob.c.id == crashed.id).update_all(
        {"lease_expires": datetime.now(timezone.utc) - timedelta(seconds=1)}
    )

    taken_over = await queue.claim("worker:b:2", lease_ttl=30, timeout=10)

    assert taken_over is not None
    assert taken_over.id == crashed.id
    assert taken_over.attempts == 2, "the crashed attempt still counts"
    row = await _row()
    assert (row.lease_owner or "").startswith("worker:b:2")


async def test_a_heartbeat_renews_only_the_owner_lease(bound) -> None:
    repo = await _repository()
    queue = CaptureQueueData(settings=_settings())
    await queue.enqueue(KIND_RUN_ARCHIVE, RUN_ID, repository_id=repo.id or 0)
    claimed = await queue.claim("worker:a:1", lease_ttl=5, timeout=10)
    assert claimed is not None
    before = (await _row()).lease_expires

    assert await queue.heartbeat(claimed.id, "someone:else", lease_ttl=30) is False
    assert await queue.heartbeat(claimed.id, "worker:a:1", lease_ttl=30) is True

    row = await _row()
    assert row.lease_expires is not None and before is not None
    assert row.lease_expires > before


async def test_failures_back_off_then_drop(bound) -> None:
    """Exponential backoff until the attempt limit, then a terminal ``dropped``."""
    repo = await _repository()
    queue = CaptureQueueData(settings=_settings(max_attempts=3))
    await queue.enqueue(KIND_RUN_ARCHIVE, RUN_ID, repository_id=repo.id or 0)
    owner = "worker:a:1"

    claimed = await queue.claim(owner, lease_ttl=30, timeout=10)
    assert claimed is not None
    assert await queue.fail(claimed.id, owner, "boom", max_attempts=3, delay=5.0) == STATE_FAILED
    row = await _row()
    assert row.not_before is not None
    # Against the row's own heartbeat, not the local clock: the server's clock
    # is the one that wrote both, and the two machines need not agree.
    assert row.heartbeat_at is not None
    assert row.not_before > row.heartbeat_at, "a failure must back off"
    first_delay = (row.not_before - row.heartbeat_at).total_seconds()

    for attempt in (2, 3):
        await AsyncCaptureJob.for_target(KIND_RUN_ARCHIVE, RUN_ID).update_all(
            {"not_before": datetime.now(timezone.utc) - timedelta(seconds=1)}
        )
        claimed = await queue.claim(owner, lease_ttl=30, timeout=10)
        assert claimed is not None and claimed.attempts == attempt
        state = await queue.fail(claimed.id, owner, "boom", max_attempts=3, delay=5.0)
        assert state == (STATE_DROPPED if attempt == 3 else STATE_FAILED)

    row = await _row()
    assert row.state == STATE_DROPPED
    assert row.finished_at is not None
    assert row.last_reason == "boom"
    assert 4.9 <= first_delay <= 6.0, "the first backoff is the base delay"


async def test_a_lost_lease_writes_nothing(bound) -> None:
    """A worker whose lease was taken over cannot overwrite the new holder."""
    repo = await _repository()
    queue = CaptureQueueData(settings=_settings())
    await queue.enqueue(KIND_RUN_ARCHIVE, RUN_ID, repository_id=repo.id or 0)
    first = await queue.claim("worker:a:1", lease_ttl=30, timeout=10)
    assert first is not None
    await AsyncCaptureJob.query().where(AsyncCaptureJob.c.id == first.id).update_all(
        {"lease_expires": datetime.now(timezone.utc) - timedelta(seconds=1)}
    )
    second = await queue.claim("worker:b:2", lease_ttl=30, timeout=10)
    assert second is not None

    assert await queue.finish(first.id, "worker:a:1") is False
    assert await queue.fail(first.id, "worker:a:1", "late", max_attempts=3, delay=0) is None
    row = await _row()
    assert row.state == "leased"
    assert (row.lease_owner or "").startswith("worker:b:2")


# -- C3: the worker around the queue ------------------------------------------


class _Executor:
    """A capture executor with one scripted answer per call."""

    def __init__(self, *outcomes: CaptureOutcome, block: bool = False) -> None:
        self._outcomes = list(outcomes)
        self.calls = 0
        self.block = block
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def execute(self, job: ClaimedCaptureJob) -> CaptureOutcome:
        self.calls += 1
        self.started.set()
        if self.block:
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                self.cancelled.set()
                raise
        return self._outcomes.pop(0) if self._outcomes else CaptureOutcome.success()


def _worker(queue: CaptureQueueData, executor: object, **overrides: object) -> CaptureWorker:
    return CaptureWorker(
        queue=queue,
        executor=executor,  # type: ignore[arg-type]
        settings=_settings(**overrides),
        poll_interval=0.01,
    )


async def test_the_worker_marks_a_completed_capture_done(bound) -> None:
    repo = await _repository()
    queue = CaptureQueueData(settings=_settings())
    await queue.enqueue(KIND_RUN_ARCHIVE, RUN_ID, repository_id=repo.id or 0)

    assert await _worker(queue, _Executor()).run_once() is True

    row = await _row()
    assert row.state == STATE_DONE
    assert row.finished_at is not None
    assert row.last_reason is None


async def test_the_worker_records_a_failure_and_backs_off(bound) -> None:
    repo = await _repository()
    queue = CaptureQueueData(settings=_settings())
    await queue.enqueue(KIND_RUN_ARCHIVE, RUN_ID, repository_id=repo.id or 0)

    assert await _worker(queue, _Executor(CaptureOutcome.retry("boom"))).run_once() is True

    row = await _row()
    assert row.state == STATE_FAILED
    assert row.attempts == 1
    assert row.last_reason == "boom"
    assert row.not_before is not None and row.not_before > datetime.now(timezone.utc)


async def test_the_worker_drops_after_the_attempt_limit(bound) -> None:
    repo = await _repository()
    queue = CaptureQueueData(settings=_settings(max_attempts=3))
    await queue.enqueue(KIND_RUN_ARCHIVE, RUN_ID, repository_id=repo.id or 0)
    # Two attempts already failed; the third claim is the last one.
    await AsyncCaptureJob.for_target(KIND_RUN_ARCHIVE, RUN_ID).update_all(
        {
            "attempts": 2,
            "not_before": datetime.now(timezone.utc) - timedelta(seconds=1),
        }
    )

    assert await _worker(queue, _Executor(CaptureOutcome.retry("boom"))).run_once() is True

    row = await _row()
    assert row.state == STATE_DROPPED
    assert row.attempts == 3
    assert row.finished_at is not None


async def test_cancel_requested_stops_the_download(bound) -> None:
    """A cooperative cancel cancels the running task, not just a future claim."""
    repo = await _repository()
    queue = CaptureQueueData(settings=_settings(heartbeat_seconds=0.02))
    await queue.enqueue(KIND_RUN_ARCHIVE, RUN_ID, repository_id=repo.id or 0)
    executor = _Executor(block=True)
    worker = _worker(queue, executor, heartbeat_seconds=0.02)

    task = asyncio.create_task(worker.run_once())
    await asyncio.wait_for(executor.started.wait(), timeout=2)
    row = await _row()
    assert await queue.request_cancel(row.id) is True
    await asyncio.wait_for(executor.cancelled.wait(), timeout=2)
    await asyncio.wait_for(task, timeout=2)

    row = await _row()
    assert row.state == STATE_CANCELLED
    assert row.last_reason == "cancel_requested"


async def test_a_row_cancelled_before_the_claim_is_never_downloaded(bound) -> None:
    repo = await _repository()
    queue = CaptureQueueData(settings=_settings())
    await queue.enqueue(KIND_RUN_ARCHIVE, RUN_ID, repository_id=repo.id or 0)
    row = await _row()
    assert await queue.request_cancel(row.id) is True
    executor = _Executor()

    assert await _worker(queue, executor).run_once() is True

    assert executor.calls == 0
    row = await _row()
    assert row.state == STATE_CANCELLED


async def test_the_worker_does_not_inherit_the_callers_connection_context(bound) -> None:
    """A worker started from a request must not keep the request's connection.

    ``asyncio.create_task`` copies the current context, which holds the pooled
    connection the request was bound to. The loops are created in a fresh one,
    so the capture runs with no binding and borrows its own connections.
    """
    import contextvars

    request_context = contextvars.ContextVar("request_context", default="none")
    seen: list[str] = []
    ran = asyncio.Event()

    class _ContextExecutor:
        async def execute(self, job: ClaimedCaptureJob) -> CaptureOutcome:
            seen.append(request_context.get())
            ran.set()
            return CaptureOutcome.success()

    repo = await _repository()
    queue = CaptureQueueData(settings=_settings())
    await queue.enqueue(KIND_RUN_ARCHIVE, RUN_ID, repository_id=repo.id or 0)
    worker = _worker(queue, _ContextExecutor())

    token = request_context.set("the request connection")
    try:
        await worker.start()
        # Wait on the executor, not on the row: the test body must not query
        # the same connection the worker loop is using.
        await asyncio.wait_for(ran.wait(), timeout=2)
    finally:
        request_context.reset(token)
        await worker.stop()

    assert seen == ["none"], "the worker inherited the caller's connection"
    assert (await _row()).state == STATE_DONE


async def test_the_owner_names_the_instance_the_pid_and_a_nonce() -> None:
    queue = CaptureQueueData(settings=_settings())
    worker = CaptureWorker(
        queue=queue, executor=_Executor(), settings=_settings(), instance_id="node-a"
    )

    first = worker.owner
    assert first.startswith(f"node-a:{os.getpid()}:")
    assert first != worker.owner, "two claims must not share an owner"


# -- C3/C4: the executor reuses the capture code ------------------------------


async def test_a_missing_repository_credential_is_a_named_reason(bound) -> None:
    """No service credential means no download -- and the reason says so."""
    repo = await _repository()
    logs = _RecordingLogs()
    executor = LogCaptureExecutor(
        queue=CaptureQueueData(settings=_settings()),
        runs_data=RunData(),
        logs=logs,  # type: ignore[arg-type]
        readers=object(),
        credential_for=_no_credential,
    )

    outcome = await executor.execute(_claimed(repository_id=repo.id or 0))

    assert outcome.reason == "credential_unavailable"
    assert outcome.retryable is True
    assert logs.calls == 0, "the download started without a credential"


async def test_a_queued_run_archive_is_captured_by_the_worker(bound) -> None:
    """End to end: enqueue -> claim -> archive download -> step rows -> done."""
    fake = _fake_public()
    repo = await subscribe(fake, full_name=REPO)
    run = await RunData().adopt_run(repo, _run_payload())
    await RunData().store_job(run, _job_payload())
    fake.run_log_archive = _archive()
    queue = CaptureQueueData(settings=_settings())
    executor = LogCaptureExecutor(
        queue=queue,
        runs_data=RunData(),
        logs=RunLogCapture(
            readers=GithubRuns(fake),
            runs_data=RunData(),
            settings=LogSettings(capture_retry_attempts=2, capture_retry_delay_seconds=0),
        ),
        readers=GithubRuns(fake),
        credential_for=_credential,
    )
    await queue.enqueue(KIND_RUN_ARCHIVE, RUN_ID, repository_id=repo.id or 0)

    assert await _worker(queue, executor).run_once() is True

    row = await _row()
    assert row.state == STATE_DONE
    assert await AsyncStepLog.query().count() == 1


# -- C2: the webhook produces, it does not download ---------------------------


def _fake_public() -> FakeGithub:
    fake = FakeGithub()
    fake.repo_info = {
        "id": REPO_GH_ID,
        "owner": {"login": "acme"},
        "name": "demo",
        "full_name": REPO,
        "is_private": False,
        "default_branch": "main",
    }
    fake.jobs = [{**_job_payload(), "run_id": RUN_ID}]
    return fake


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _run_payload(*, status: str = "completed") -> dict:
    return {
        "id": RUN_ID,
        "run_number": 3,
        "run_attempt": 1,
        "event": "push",
        "status": status,
        "conclusion": "failure" if status == "completed" else None,
        "head_branch": "main",
        "head_sha": "a" * 40,
        "created_at": _stamp(),
        "run_started_at": _stamp(),
        "completed_at": _stamp() if status == "completed" else None,
        "workflow_id": 7,
        "path": ".github/workflows/ci.yml",
        "name": "CI",
    }


def _job_payload() -> dict:
    return {
        "id": JOB_ID,
        "name": "build",
        "status": "completed",
        "conclusion": "failure",
        "runner_name": "ubuntu-latest",
        "started_at": _stamp(),
        "completed_at": _stamp(),
        "steps": [
            {
                "number": 1,
                "name": "Run tests",
                "status": "completed",
                "conclusion": "failure",
                "started_at": _stamp(),
                "completed_at": _stamp(),
            }
        ],
    }


def _archive() -> bytes:
    return make_archive(
        {
            "build/1_Run tests.txt": "one failure\n",
            "build/system.txt": "Requested labels: ubuntu-latest\n",
        }
    )


async def test_a_completed_run_delivery_enqueues_instead_of_downloading(bound) -> None:
    """G1: the request answers GitHub after one insert, with no archive fetch."""
    fake = _fake_public()
    repo = await subscribe(fake, full_name=REPO)
    await RunData().adopt_run(repo, _run_payload(status="in_progress"))
    fake.run_log_archive = _archive()
    queue = CaptureQueueData(settings=_settings())
    service = make_webhook_service(client=fake, captures=queue)

    result = await service.process_webhook(
        "workflow_run",
        {
            "action": "completed",
            "repository": {"id": REPO_GH_ID, "full_name": REPO},
            "workflow_run": _run_payload(),
        },
        delivery_id="run-1",
    )

    assert result["handled"] is True
    assert fake.run_log_calls == [], "the delivery downloaded the archive inline"
    rows = await AsyncCaptureJob.query().all()
    assert [(row.kind, row.run_id, row.job_id, row.repository_id) for row in rows] == [
        (KIND_RUN_ARCHIVE, RUN_ID, None, repo.id)
    ]


async def test_a_completed_run_delivery_records_only_itself(bound) -> None:
    """The ledger says 'processed': the capture has not happened yet."""
    from rhosocial.github_actions_tracker.models import AsyncWebhookDelivery

    fake = _fake_public()
    repo = await subscribe(fake, full_name=REPO)
    await RunData().adopt_run(repo, _run_payload(status="in_progress"))
    service = make_webhook_service(client=fake, captures=CaptureQueueData(settings=_settings()))

    await service.process_webhook(
        "workflow_run",
        {
            "action": "completed",
            "repository": {"id": REPO_GH_ID, "full_name": REPO},
            "workflow_run": _run_payload(),
        },
        delivery_id="run-1",
    )

    rows = await AsyncWebhookDelivery.query().all()
    assert len(rows) == 1
    assert rows[0].reason == "processed"


async def test_a_failed_job_delivery_enqueues_its_log(bound) -> None:
    fake = _fake_public()
    repo = await subscribe(fake, full_name=REPO)
    run = await RunData().adopt_run(repo, _run_payload())
    await RunData().store_job(run, _job_payload())
    queue = CaptureQueueData(settings=_settings())
    service = make_webhook_service(client=fake, captures=queue)

    await service.handle_workflow_job(
        {
            "action": "completed",
            "repository": {"id": REPO_GH_ID, "full_name": REPO},
            "workflow_job": {**_job_payload(), "run_id": RUN_ID},
        }
    )

    rows = await AsyncCaptureJob.query().all()
    assert [(row.kind, row.run_id, row.job_id) for row in rows] == [(KIND_JOB_LOG, RUN_ID, JOB_ID)]


# -- C1: the row holds no log text --------------------------------------------


async def test_the_queue_table_has_no_place_for_log_text(bound) -> None:
    """A queue row is ids, state and timestamps -- the log lives in its own table."""
    from rhosocial.github_actions_tracker.models.impl.postgres.model import SCHEMA

    table = next(item for item in SCHEMA.tables if item.name == "ghat_capture_jobs")
    names = {column.name for column in table.columns}

    assert names == {
        "id",
        "kind",
        "run_id",
        "job_id",
        "repository_id",
        "state",
        "attempts",
        "not_before",
        "lease_owner",
        "lease_expires",
        "heartbeat_at",
        "cancel_requested",
        "deadline",
        "last_reason",
        "created_at",
        "finished_at",
    }
    assert not names & {"log_content", "payload", "body", "text"}

    repo = await _repository()
    queue = CaptureQueueData(settings=_settings())
    await queue.enqueue(KIND_JOB_LOG, RUN_ID, JOB_ID, repository_id=repo.id or 0)
    row = await _row(KIND_JOB_LOG)
    assert not hasattr(row, "log_content")


# -- C5: observability --------------------------------------------------------


async def test_the_summary_counts_every_state_and_the_oldest_wait(bound) -> None:
    """One read answers "what is in the queue": counts, oldest pending, reasons."""
    repo = await _repository()
    queue = CaptureQueueData(settings=_settings())
    await queue.enqueue(KIND_RUN_ARCHIVE, RUN_ID, repository_id=repo.id or 0)
    await queue.enqueue(KIND_RUN_ARCHIVE, RUN_ID + 1, repository_id=repo.id or 0)
    claimed = await queue.claim("worker:a:1", lease_ttl=30, timeout=10)
    assert claimed is not None
    await queue.finish(claimed.id, "worker:a:1", state=STATE_DROPPED, reason="boom")

    summary = await queue.summary()

    assert summary.total == 2
    assert (summary.pending, summary.leased) == (1, 0)
    assert summary.dropped == 1
    assert summary.terminal_reasons == {"boom": 1}
    assert summary.oldest_pending_at is not None
    assert summary.oldest_pending_age_seconds is not None
    assert summary.oldest_pending_age_seconds >= 0


async def test_an_expired_lease_is_counted_as_such(bound) -> None:
    """A leased row whose lease ran out is claimable; the summary says so."""
    repo = await _repository()
    queue = CaptureQueueData(settings=_settings())
    await queue.enqueue(KIND_RUN_ARCHIVE, RUN_ID, repository_id=repo.id or 0)
    claimed = await queue.claim("worker:a:1", lease_ttl=30, timeout=10)
    assert claimed is not None
    await AsyncCaptureJob.query().where(AsyncCaptureJob.c.id == claimed.id).update_all(
        {"lease_expires": datetime.now(timezone.utc) - timedelta(seconds=1)}
    )

    summary = await queue.summary()

    assert (summary.leased, summary.expired_leases) == (1, 1)


async def test_the_page_filters_by_state_and_bounds_the_page(bound) -> None:
    repo = await _repository()
    queue = CaptureQueueData(settings=_settings())
    for run_id in (RUN_ID, RUN_ID + 1, RUN_ID + 2):
        await queue.enqueue(KIND_RUN_ARCHIVE, run_id, repository_id=repo.id or 0)
    claimed = await queue.claim("worker:a:1", lease_ttl=30, timeout=10)
    assert claimed is not None

    everything = await queue.page(limit=2)
    leased = await queue.page(state=STATE_LEASED)

    assert everything.total == 3
    assert len(everything.items) == 2
    assert everything.limit == 2
    assert leased.total == 1
    assert [item.id for item in leased.items] == [claimed.id]
    assert leased.state == STATE_LEASED


async def test_the_page_view_has_no_log_body_or_token(bound) -> None:
    """The shared view is field-for-field the row: ids, state, lease, reason."""
    from rhosocial.github_actions_tracker.views import CaptureJobView

    forbidden = {"log_content", "content", "body", "text", "token", "secret"}
    assert not forbidden & set(CaptureJobView.model_fields)

    repo = await _repository()
    queue = CaptureQueueData(settings=_settings())
    await queue.enqueue(KIND_JOB_LOG, RUN_ID, JOB_ID, repository_id=repo.id or 0)
    page = await queue.page()
    dumped = page.items[0].model_dump()

    assert not forbidden & set(dumped)
    assert dumped["run_id"] == RUN_ID and dumped["job_id"] == JOB_ID


# -- C6: management actions ---------------------------------------------------


async def test_requeue_reopens_a_finished_row_as_new(bound) -> None:
    repo = await _repository()
    queue = CaptureQueueData(settings=_settings())
    await queue.enqueue(KIND_RUN_ARCHIVE, RUN_ID, repository_id=repo.id or 0)
    claimed = await queue.claim("worker:a:1", lease_ttl=30, timeout=10)
    assert claimed is not None
    await queue.fail(claimed.id, "worker:a:1", "boom", max_attempts=3, delay=60)

    assert await queue.requeue(claimed.id) is True

    row = await _row()
    assert (row.state, row.attempts, row.lease_owner) == (STATE_PENDING, 0, None)
    assert row.not_before is not None and row.finished_at is None
    assert row.last_reason is None
    assert await queue.claim("worker:a:1", lease_ttl=30, timeout=10) is not None


async def test_drop_finishes_a_row_and_asks_a_worker_to_stop(bound) -> None:
    repo = await _repository()
    queue = CaptureQueueData(settings=_settings())
    await queue.enqueue(KIND_RUN_ARCHIVE, RUN_ID, repository_id=repo.id or 0)
    claimed = await queue.claim("worker:a:1", lease_ttl=30, timeout=10)
    assert claimed is not None

    assert await queue.drop(claimed.id) is True

    row = await _row()
    assert row.state == STATE_DROPPED
    assert row.cancel_requested is True
    assert row.finished_at is not None
    assert row.last_reason == "admin_dropped"
    assert row.lease_owner is None
    # A dropped row is not claimable, and the worker that held it lost the lease.
    assert await queue.claim("worker:b:2", lease_ttl=30, timeout=10) is None
    assert await queue.heartbeat(claimed.id, "worker:a:1", lease_ttl=30) is False


async def test_management_actions_answer_false_for_a_row_they_do_not_apply_to(bound) -> None:
    repo = await _repository()
    queue = CaptureQueueData(settings=_settings())
    await queue.enqueue(KIND_RUN_ARCHIVE, RUN_ID, repository_id=repo.id or 0)
    claimed = await queue.claim("worker:a:1", lease_ttl=30, timeout=10)
    assert claimed is not None
    await queue.finish(claimed.id, "worker:a:1")

    assert await queue.requeue(claimed.id) is True
    assert await queue.drop(9_999_999) is False


async def test_a_dropped_lease_stops_a_running_worker(bound) -> None:
    """The management action is observed by the worker, not just by the row."""
    repo = await _repository()
    queue = CaptureQueueData(settings=_settings(heartbeat_seconds=0.02))
    await queue.enqueue(KIND_RUN_ARCHIVE, RUN_ID, repository_id=repo.id or 0)
    executor = _Executor(block=True)
    worker = _worker(queue, executor, heartbeat_seconds=0.02)

    task = asyncio.create_task(worker.run_once())
    await asyncio.wait_for(executor.started.wait(), timeout=2)
    row = await _row()
    assert await queue.drop(row.id) is True
    await asyncio.wait_for(executor.cancelled.wait(), timeout=2)
    await asyncio.wait_for(task, timeout=2)

    row = await _row()
    assert row.state == STATE_DROPPED
    assert row.cancel_requested is True


# -- C7: retention ------------------------------------------------------------


async def test_retention_deletes_only_finished_rows_past_the_window(bound) -> None:
    repo = await _repository()
    queue = CaptureQueueData(settings=_settings(retention_days=7))
    for run_id in (RUN_ID, RUN_ID + 1, RUN_ID + 2):
        await queue.enqueue(KIND_RUN_ARCHIVE, run_id, repository_id=repo.id or 0)
    owner = "worker:a:1"
    old = await queue.claim(owner, lease_ttl=30, timeout=10)
    recent = await queue.claim(owner, lease_ttl=30, timeout=10)
    assert old is not None and recent is not None
    await queue.finish(old.id, owner)
    await queue.finish(recent.id, owner)
    # One finished row is eight days old, one just now, and one is still pending.
    await AsyncCaptureJob.query().where(AsyncCaptureJob.c.id == old.id).update_all(
        {"finished_at": datetime.now(timezone.utc) - timedelta(days=8)}
    )
    pending = await _row_for_run(RUN_ID + 2)

    removed = await queue.purge_finished(7)

    assert removed == 1
    remaining = {row.id for row in await AsyncCaptureJob.query().all()}
    assert remaining == {recent.id, pending.id}


async def _row_for_run(run_id: int) -> AsyncCaptureJob:
    row = await AsyncCaptureJob.for_target(KIND_RUN_ARCHIVE, run_id).one()
    assert row is not None
    return row
