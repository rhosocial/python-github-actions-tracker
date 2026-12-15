# src/rhosocial/github_actions_tracker/controllers/capture_worker.py
"""The consumer of the capture queue: claim, execute, renew, cancel, retry.

The worker owns *the lease*, not the download. One loop claims one row at a
time (``SKIP LOCKED`` guarantees two processes never get the same row), runs the
executor in its own task, and a watcher renews the lease while it runs. The
executor is a separate object because the two questions are separate: "may I
still do this" is database bookkeeping, "what does a capture do" is the existing
log-capture code.

Three properties are deliberate:

* **The download holds no connection.** The executor resolves rows in short
  borrowed scopes, then hands over to :class:`RunLogCapture`, whose own borrows
  are per database operation. A 120-second archive fetch therefore occupies no
  pool permit.
* **The lease is the authority.** A heartbeat that matches no row (the lease
  expired and another worker took it) aborts the download immediately; the
  finishing writes are guarded by ``lease_owner`` so a worker that lost the race
  cannot overwrite the winner.
* **Cancellation is cooperative, through the database.** ``cancel_requested``
  is read on every heartbeat and checked before a download starts; the download
  task is cancelled when it is set. Already-written rows stay -- the write is
  idempotent, so a retry fills the gaps.

The executor's outcome is a :class:`CaptureOutcome`: success, a retryable
reason, or a terminal one. The worker turns it into ``done`` / ``failed`` with
backoff / ``dropped``.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import os
import secrets
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

from ..config import CaptureSettings
from ..core.exceptions import GhatError
from ..models.capture_job import (
    KIND_JOB_LOG,
    KIND_RUN_ARCHIVE,
    REASON_ARCHIVE_UNAVAILABLE,
    REASON_ATTEMPT_UNAVAILABLE,
    REASON_CANCELLED,
    REASON_CREDENTIAL_UNAVAILABLE,
    REASON_JOB_GONE,
    REASON_LEASE_LOST,
    REASON_LOG_UNAVAILABLE,
    REASON_PARTIAL_CAPTURE,
    REASON_REPOSITORY_GONE,
    REASON_RUN_GONE,
    REASON_TIMEOUT,
    REASON_UNKNOWN_KIND,
    STATE_CANCELLED,
    STATE_DROPPED,
)
from .capture import CaptureQueueData, ClaimedCaptureJob
from .logs import (
    SKIP_ALREADY,
    SKIP_CLOSED,
    SKIP_DISABLED,
    SKIP_JOB_RUNNING,
    SKIP_NOT_STEP_ARCHIVE,
    SKIP_RUNNING,
    RunLogCapture,
)
from .run import RunData

logger = logging.getLogger(__name__)

#: First backoff after a failed attempt; doubles per attempt. Not a setting:
#: the retry budget (:attr:`CaptureSettings.max_attempts`) is what an operator
#: tunes, and these only shape the curve inside it.
BACKOFF_BASE_SECONDS = 5.0
#: Ceiling for that curve, so a large attempt budget stays bounded.
BACKOFF_CAP_SECONDS = 300.0
#: How long an idle loop sleeps before asking the queue again.
POLL_INTERVAL_SECONDS = 1.0
#: How often the retention sweep runs while the worker lives. Not a setting:
#: the retention *window* (``GHAT_CAPTURE_RETENTION_DAYS``) is the policy, and
#: an hourly sweep is plenty for a table cleaned by days.
RETENTION_INTERVAL_SECONDS = 3600.0


@dataclass(frozen=True)
class CaptureOutcome:
    """What one execution meant.

    ``reason`` is a stable code, never log text -- it is stored in the row and
    read by an operator to decide whether a retry can still succeed.
    """

    reason: str | None = None
    retryable: bool = True

    @property
    def ok(self) -> bool:
        """Whether the capture completed."""
        return self.reason is None

    @classmethod
    def success(cls) -> CaptureOutcome:
        """The capture ran, or there was nothing left to capture."""
        return cls()

    @classmethod
    def retry(cls, reason: str) -> CaptureOutcome:
        """A failure the next attempt could survive (timeout, archive not ready)."""
        return cls(reason=reason, retryable=True)

    @classmethod
    def terminal(cls, reason: str) -> CaptureOutcome:
        """A failure no retry can fix (the run or repository is gone)."""
        return cls(reason=reason, retryable=False)


class CaptureExecutor(Protocol):
    """What a worker runs for one claimed row."""

    async def execute(self, job: ClaimedCaptureJob) -> CaptureOutcome:
        """Do the capture. Never raises for an expected failure; returns it."""
        ...


class LogCaptureExecutor:
    """Run one capture with the existing log-capture code.

    The credential is resolved here, at execution time, from the repository --
    :class:`CaptureQueueData` stores the repository id and nothing secret. A
    missing credential is ``credential_unavailable``, a retryable failure that
    an operator sees in ``last_reason``.
    """

    def __init__(
        self,
        *,
        queue: CaptureQueueData,
        runs_data: RunData,
        logs: RunLogCapture,
        readers: Any,
        credential_for: Callable[[Any], Awaitable[Any | None]],
        retries: int = 3,
        retry_delay_seconds: float = 5.0,
    ) -> None:
        self._queue = queue
        self._runs_data = runs_data
        self._logs = logs
        self._readers = readers
        self._credential_for = credential_for
        self._retries = retries
        self._retry_delay = retry_delay_seconds

    async def execute(self, job: ClaimedCaptureJob) -> CaptureOutcome:
        """Resolve what the row names, then capture -- the download outside the scope."""
        try:
            async with self._queue.connection():
                repo = await self._runs_data.repository_by_id(job.repository_id)
                if repo is None:
                    return CaptureOutcome.terminal(REASON_REPOSITORY_GONE)
                # The repository-level service credential, never a user token:
                # this row has no user behind it. A binding that cannot be
                # resolved (deleted or deactivated credential) is the same
                # answer as no binding: nothing can authorize the download.
                try:
                    credential = await self._credential_for(repo)
                except Exception as exc:  # noqa: BLE001 - reported as one reason
                    logger.warning(
                        "Capture job %s: credential of repository %s unusable: %s",
                        job.id,
                        job.repository_id,
                        exc,
                    )
                    return CaptureOutcome.retry(REASON_CREDENTIAL_UNAVAILABLE)
                if credential is None:
                    return CaptureOutcome.retry(REASON_CREDENTIAL_UNAVAILABLE)
                run = await self._runs_data.run(job.run_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a row failure is an outcome, not a crash
            return CaptureOutcome.retry(type(exc).__name__)

        if run is None:
            return CaptureOutcome.terminal(REASON_RUN_GONE)
        if job.kind == KIND_RUN_ARCHIVE:
            return await self._capture_run(repo, run)
        if job.kind == KIND_JOB_LOG:
            return await self._capture_job(job, repo, run)
        return CaptureOutcome.terminal(REASON_UNKNOWN_KIND)

    # -- the two kinds --------------------------------------------------------

    async def _capture_run(self, repo: Any, run: Any) -> CaptureOutcome:
        """Download the run archive and write its step files (idempotent)."""
        view = await self._logs.ensure(
            repo,
            run,
            retry=True,
            attempts=self._retries,
            delay=self._retry_delay,
        )
        reason = view.skipped_reason
        if reason is None:
            if view.missing_steps:
                # Some files were not in the archive yet; GitHub writes them
                # asynchronously, so the next attempt can still add rows.
                return CaptureOutcome.retry(REASON_PARTIAL_CAPTURE)
            return CaptureOutcome.success()
        if reason in (
            SKIP_ALREADY,
            SKIP_CLOSED,
            SKIP_DISABLED,
            SKIP_NOT_STEP_ARCHIVE,
        ):
            # Nothing more can or need be captured: the window is GitHub's
            # deadline for fetching, and what was fetched stays readable.
            return CaptureOutcome.success()
        if reason == "partial_capture":
            return CaptureOutcome.retry(REASON_PARTIAL_CAPTURE)
        if reason == "archive_unavailable":
            return CaptureOutcome.retry(REASON_ARCHIVE_UNAVAILABLE)
        if reason in (SKIP_RUNNING, SKIP_JOB_RUNNING):
            # Raced with the attempt/step rows catching up; retry shortly.
            return CaptureOutcome.retry(reason)
        return CaptureOutcome.retry(reason)

    async def _capture_job(self, job: ClaimedCaptureJob, repo: Any, run: Any) -> CaptureOutcome:
        """Fetch one failed job's merged log and store it."""
        async with self._queue.connection():
            job_row = await self._runs_data.job(job.job_id or 0)
            attempt = await self._runs_data.latest_attempt(run)
        if job_row is None:
            return CaptureOutcome.terminal(REASON_JOB_GONE)
        if attempt is None or attempt.github_created_at is None:
            return CaptureOutcome.retry(REASON_ATTEMPT_UNAVAILABLE)
        try:
            content = await self._readers.get_job_logs(repo.full_name, job.job_id or 0)
        except GhatError as exc:
            status = getattr(exc, "status_code", None)
            # 404 is "the archive is not ready (or is gone)": the next attempt
            # is worth it while the run is young, and the read path repairs it
            # after that.
            return CaptureOutcome.retry(
                REASON_LOG_UNAVAILABLE if status == 404 else type(exc).__name__
            )
        await self._runs_data.store_log(job_row, content, attempt)
        return CaptureOutcome.success()


class CaptureWorker:
    """Consume the capture queue under a lease, with a bounded number of loops.

    Args:
        queue: The rows (claim, heartbeat, finish).
        executor: What runs one capture.
        settings: Queue and lease numbers.
        instance_id: The instance name in ``lease_owner``. Empty falls back to
            the configured id, then to the host name.
        poll_interval: Seconds an idle loop waits before asking again.
    """

    def __init__(
        self,
        *,
        queue: CaptureQueueData,
        executor: CaptureExecutor,
        settings: CaptureSettings,
        instance_id: str = "",
        poll_interval: float = POLL_INTERVAL_SECONDS,
    ) -> None:
        self._queue = queue
        self._executor = executor
        self._settings = settings
        self._instance = instance_id or settings.instance_id or socket.gethostname()
        self._poll_interval = max(0.001, poll_interval)
        self._tasks: list[asyncio.Task[None]] = []
        self._retention: asyncio.Task[None] | None = None
        self._closing = False
        self._wake = asyncio.Event()

    # -- lifecycle ------------------------------------------------------------

    @property
    def lease_ttl(self) -> float:
        """How long a lease survives without a heartbeat.

        Three heartbeat intervals: one missed beat is a hiccup, two in a row is
        already suspicious, and a crashed worker's row is reclaimable soon
        after. Never below five seconds, so a tiny test heartbeat does not make
        the lease expire between two statements.
        """
        return max(self._settings.heartbeat_seconds * 3, 5.0)

    @property
    def owner(self) -> str:
        """A fresh lease owner: ``<instance>:<pid>:<rand>``."""
        return f"{self._instance}:{os.getpid()}:{secrets.token_hex(4)}"

    async def start(self) -> None:
        """Start the configured number of loops; idempotent.

        Tasks are created in a fresh context: a worker started from a request
        would otherwise inherit that request's connection binding and keep using
        a connection the response already returned to the pool.
        """
        if self._tasks:
            return
        self._closing = False
        for _ in range(self._settings.workers):
            self._tasks.append(self._spawn(self._loop()))
        # Retention rides the worker's lifespan: a process that consumes the
        # queue is the one that owns keeping it bounded, and a deployment with
        # no worker must not delete rows another process is still working on.
        self._retention = self._spawn(self._retention_loop())
        logger.info(
            "Capture worker started: instance=%s workers=%d",
            self._instance,
            len(self._tasks),
        )

    async def stop(self) -> None:
        """Stop claiming and let in-flight captures finish within their budget.

        A lease that is still unfinished after the wait is cancelled and left
        to expire -- the plan's contract: the row is reclaimable, and a shutdown
        does not wait forever for a download the process may not be able to
        finish.
        """
        if not self._tasks and self._retention is None:
            return
        self._closing = True
        self._wake.set()
        retention, self._retention = self._retention, None
        if retention is not None:
            retention.cancel()
            await asyncio.gather(retention, return_exceptions=True)
        tasks, self._tasks = self._tasks, []
        budget = self._settings.timeout_seconds + self._settings.heartbeat_seconds
        _, pending = await asyncio.wait(tasks, timeout=budget)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
            logger.warning("Capture worker stopped with %d unfinished job(s)", len(pending))
        logger.info("Capture worker stopped: instance=%s", self._instance)

    def _spawn(self, coroutine: Any) -> asyncio.Task[None]:
        """Create the task in an empty context (see :meth:`start`)."""
        started: list[asyncio.Task[None]] = []

        def start() -> None:
            started.append(asyncio.create_task(coroutine))

        contextvars.Context().run(start)
        return started[0]

    # -- one unit -------------------------------------------------------------

    async def run_once(self) -> bool:
        """Claim and run one row; ``False`` when the queue had nothing to claim."""
        owner = self.owner
        claimed = await self._queue.claim(
            owner,
            lease_ttl=self.lease_ttl,
            timeout=self._settings.timeout_seconds,
        )
        if claimed is None:
            return False
        if await self._queue.cancel_requested(claimed.id):
            await self._queue.finish(
                claimed.id, owner, state=STATE_CANCELLED, reason=REASON_CANCELLED
            )
            return True
        await self._run(claimed, owner)
        return True

    async def _run(self, job: ClaimedCaptureJob, owner: str) -> None:
        """Run one claimed row and write its outcome, watching the lease."""
        reason_box: list[str] = []
        work = asyncio.create_task(self._executor.execute(job))
        watcher = asyncio.create_task(self._watch(job, owner, work, reason_box))
        try:
            try:
                outcome = await asyncio.wait_for(work, timeout=self._settings.timeout_seconds)
            except asyncio.TimeoutError:
                outcome = CaptureOutcome.retry(REASON_TIMEOUT)
            except asyncio.CancelledError:
                if reason_box:
                    outcome = CaptureOutcome.retry(reason_box[0])
                elif self._closing:
                    raise
                else:
                    outcome = CaptureOutcome.retry(REASON_CANCELLED)
            except Exception as exc:  # noqa: BLE001 - a failed row is not a dead loop
                logger.warning("Capture job %s raised: %s", job.id, exc)
                outcome = CaptureOutcome.retry(type(exc).__name__)
        finally:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher

        if outcome.ok:
            await self._queue.finish(job.id, owner)
        elif outcome.reason == REASON_CANCELLED:
            await self._queue.finish(job.id, owner, state=STATE_CANCELLED, reason=REASON_CANCELLED)
        elif outcome.retryable:
            delay = min(
                BACKOFF_CAP_SECONDS,
                BACKOFF_BASE_SECONDS * 2 ** max(0, job.attempts - 1),
            )
            await self._queue.fail(
                job.id,
                owner,
                outcome.reason or "failed",
                max_attempts=self._settings.max_attempts,
                delay=delay,
            )
        else:
            await self._queue.finish(job.id, owner, state=STATE_DROPPED, reason=outcome.reason)

    async def _watch(
        self,
        job: ClaimedCaptureJob,
        owner: str,
        work: asyncio.Task[CaptureOutcome],
        reason_box: list[str],
    ) -> None:
        """Renew the lease and honour cancellation while ``work`` runs."""
        while not work.done():
            await asyncio.sleep(self._settings.heartbeat_seconds)
            if work.done():
                return
            try:
                renewed = await self._queue.heartbeat(job.id, owner, lease_ttl=self.lease_ttl)
            except Exception as exc:  # noqa: BLE001 - a lost heartbeat is not a lost loop
                logger.warning("Capture job %s heartbeat failed: %s", job.id, exc)
                continue
            if not renewed:
                reason_box.append(REASON_LEASE_LOST)
                work.cancel()
                return
            if await self._queue.cancel_requested(job.id):
                reason_box.append(REASON_CANCELLED)
                work.cancel()
                return

    # -- the loop -------------------------------------------------------------

    async def _loop(self) -> None:
        """Claim until stopped; an idle queue is a short sleep, not a spin."""
        while not self._closing:
            try:
                ran = await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - the loop outlives one failed row
                logger.warning("Capture worker iteration failed: %s: %s", type(exc).__name__, exc)
                ran = False
            if not ran:
                await self._pause()

    async def _pause(self) -> None:
        """Sleep until the poll interval passes or shutdown wakes the loop."""
        self._wake.clear()
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._wake.wait(), timeout=self._poll_interval)

    async def _retention_loop(self) -> None:
        """Delete finished rows past the retention window, once per interval.

        A failure is logged and retried on the next round: retention is
        housekeeping, and a database hiccup must not take the whole consumer
        down with it.
        """
        while not self._closing:
            try:
                removed = await self._queue.purge_finished(self._settings.retention_days)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - housekeeping outlives one failure
                logger.warning("Capture retention sweep failed: %s: %s", type(exc).__name__, exc)
            else:
                if removed:
                    logger.info(
                        "Capture retention removed %d row(s) older than %d day(s)",
                        removed,
                        self._settings.retention_days,
                    )
            await asyncio.sleep(RETENTION_INTERVAL_SECONDS)


__all__ = [
    "BACKOFF_BASE_SECONDS",
    "BACKOFF_CAP_SECONDS",
    "CaptureExecutor",
    "CaptureOutcome",
    "CaptureWorker",
    "LogCaptureExecutor",
]
