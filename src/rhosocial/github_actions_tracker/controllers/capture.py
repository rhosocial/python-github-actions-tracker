# src/rhosocial/github_actions_tracker/controllers/capture.py
"""The persistent capture queue: production, claiming and lifecycle.

The in-process executor this replaces had no table: a restart forgot the work,
and two processes could not tell each other what they were doing. The queue is
one row per unit of work in ``ghat_capture_jobs``, and every operation that has
to be atomic is one SQL statement:

* **enqueue** is ``INSERT ... ON CONFLICT DO NOTHING`` (with the freshness
  guard in the same statement), so a redelivery cannot create a second row;
* **claim** is ``UPDATE ... WHERE id = (SELECT ... FOR UPDATE SKIP LOCKED)``, one
  statement so the row lock and the state change cannot be separated -- the
  connection is in autocommit mode, and a two-statement claim would release the
  lock between them;
* **heartbeat** and **finish** are guarded by ``lease_owner``: a worker whose
  lease was reclaimed writes nothing.

`repository_id` is on the row and a token is not. The worker resolves the
repository-level service credential when it executes (``credential_unavailable``
when there is none) -- never a user token, and never a secret stored in a queue
row that outlives the request that made it.

Raw SQL here is deliberate: the ORM's expression surface has no
``FOR UPDATE SKIP LOCKED`` claim or ``ON CONFLICT`` with a conditional
``SELECT``, and splitting these into read-then-write would reintroduce the race
the single statement removes.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

from rhosocial.activerecord.backend.options import ExecutionOptions
from rhosocial.activerecord.backend.schema.statement_type import StatementType

from ..config import CaptureSettings
from ..models.capture_job import (
    KIND_RUN_ARCHIVE,
    STATE_CANCELLED,
    STATE_DONE,
    STATE_DROPPED,
    AsyncCaptureJob,
)
from .mixins import DatabaseConnectionMixin

logger = logging.getLogger(__name__)

#: Every statement below is DML with a ``RETURNING`` clause (or a plain
#: ``SELECT``), so the result set must be asked for: ``execute`` defaults to
#: DDL and would run the statement and throw its returned rows away.
_RETURNING = ExecutionOptions(stmt_type=StatementType.DML, process_result_set=True)
_SELECT = ExecutionOptions(stmt_type=StatementType.DQL)

#: Insert one row unless the same target finished recently. The freshness
#: window lives in the statement, not in a read before it: read-then-insert is
#: the race the unique key would then have to absorb anyway.
_INSERT = """
INSERT INTO ghat_capture_jobs (kind, run_id, job_id, repository_id, state, not_before)
SELECT %s, %s, %s, %s, 'pending', now()
WHERE NOT EXISTS (
    SELECT 1 FROM ghat_capture_jobs
    WHERE kind = %s AND run_id = %s AND job_id IS NOT DISTINCT FROM %s
      AND state = 'done'
      AND finished_at IS NOT NULL
      AND finished_at > now() - make_interval(secs => %s)
)
ON CONFLICT (kind, run_id, job_id) DO NOTHING
RETURNING id
"""

#: Give a terminal row a new life. Only a finished target older than the
#: freshness window is reopened; a pending or leased row stays as it is, which
#: is what makes a duplicate delivery cheap.
_REOPEN = """
UPDATE ghat_capture_jobs
SET state = 'pending', attempts = 0, not_before = now(),
    lease_owner = NULL, lease_expires = NULL, heartbeat_at = NULL,
    deadline = NULL, last_reason = NULL, finished_at = NULL,
    cancel_requested = FALSE, repository_id = %s
WHERE kind = %s AND run_id = %s AND job_id IS NOT DISTINCT FROM %s
  AND state IN ('done', 'dropped', 'cancelled')
  AND (
      state <> 'done'
      OR finished_at IS NULL
      OR finished_at <= now() - make_interval(secs => %s)
  )
RETURNING id
"""

#: Take the oldest claimable row. A row is claimable when it is due, or when its
#: lease expired (the worker that held it crashed). ``attempts`` increments
#: here, so a crash still counts against the retry limit.
_CLAIM = """
UPDATE ghat_capture_jobs AS j
SET state = 'leased',
    lease_owner = %s,
    lease_expires = now() + make_interval(secs => %s),
    heartbeat_at = now(),
    deadline = now() + make_interval(secs => %s),
    attempts = j.attempts + 1,
    last_reason = NULL
WHERE j.id = (
    SELECT c.id
    FROM ghat_capture_jobs AS c
    WHERE (c.state IN ('pending', 'failed') AND c.not_before <= now())
       OR (c.state = 'leased' AND c.lease_expires IS NOT NULL AND c.lease_expires < now())
    ORDER BY c.not_before ASC, c.id ASC
    FOR UPDATE SKIP LOCKED
    LIMIT 1
)
RETURNING j.id, j.kind, j.run_id, j.job_id, j.repository_id, j.attempts, j.deadline
"""

_HEARTBEAT = """
UPDATE ghat_capture_jobs
SET lease_expires = now() + make_interval(secs => %s), heartbeat_at = now()
WHERE id = %s AND lease_owner = %s
RETURNING id
"""

_CANCEL_REQUESTED = "SELECT cancel_requested FROM ghat_capture_jobs WHERE id = %s"

_REQUEST_CANCEL = """
UPDATE ghat_capture_jobs
SET cancel_requested = TRUE
WHERE id = %s AND state IN ('pending', 'leased', 'failed')
RETURNING id
"""

#: Lease-guarded terminal write. ``lease_owner`` in the predicate is what keeps
#: a worker that lost its lease from overwriting the new holder's row.
_FINISH = """
UPDATE ghat_capture_jobs
SET state = %s, finished_at = now(), last_reason = %s,
    lease_owner = NULL, lease_expires = NULL
WHERE id = %s AND lease_owner = %s
RETURNING id
"""

#: One failed claim: back off, or drop once the attempts are spent. The
#: decision reads ``attempts`` from the row in the same statement, so two
#: writers cannot disagree about which attempt this was.
_FAIL = """
UPDATE ghat_capture_jobs
SET state = CASE WHEN attempts >= %s THEN 'dropped' ELSE 'failed' END,
    last_reason = %s,
    not_before = CASE
        WHEN attempts >= %s THEN not_before
        ELSE now() + make_interval(secs => %s)
    END,
    finished_at = CASE WHEN attempts >= %s THEN now() ELSE NULL END,
    lease_owner = NULL, lease_expires = NULL
WHERE id = %s AND lease_owner = %s
RETURNING state, attempts
"""


@dataclass(frozen=True)
class ClaimedCaptureJob:
    """One row a worker now owns, as the claim returned it."""

    id: int
    kind: str
    run_id: int
    job_id: int | None
    repository_id: int
    attempts: int
    deadline: datetime | None


class CaptureQueueData(DatabaseConnectionMixin):
    """The rows behind the queue: one method per operation a producer or consumer needs."""

    def __init__(
        self,
        *,
        database=None,
        settings: CaptureSettings | None = None,
        **kwargs,
    ) -> None:
        super().__init__(database=database, **kwargs)
        self._settings = settings or CaptureSettings()

    # -- production -----------------------------------------------------------

    async def enqueue(
        self,
        kind: str,
        run_id: int,
        job_id: int | None = None,
        *,
        repository_id: int,
        freshness_seconds: int | None = None,
    ) -> int | None:
        """Queue one capture, or answer ``None`` when it is already covered.

        Args:
            kind: ``run_archive`` or ``job_log``.
            run_id: GitHub run id.
            job_id: GitHub job id for ``job_log``; ``None`` for a run archive.
            repository_id: Local repository row, the address of the credential.
            freshness_seconds: Override the configured freshness window.

        Returns:
            The row id that is now queued, or ``None`` when a fresh done row or
            an active row already covers the target.
        """
        freshness = (
            self._settings.freshness_seconds
            if freshness_seconds is None
            else max(0, freshness_seconds)
        )
        async with self.connection():
            backend = AsyncCaptureJob.backend()
            inserted = await backend.execute(
                _INSERT,
                (kind, run_id, job_id, repository_id, kind, run_id, job_id, freshness),
                options=_RETURNING,
            )
            if inserted.data:
                return int(inserted.data[0]["id"])
            reopened = await backend.execute(
                _REOPEN, (repository_id, kind, run_id, job_id, freshness), options=_RETURNING
            )
            if reopened.data:
                logger.info(
                    "Reopened capture job %s for %s run=%s job=%s",
                    reopened.data[0]["id"],
                    kind,
                    run_id,
                    job_id,
                )
                return int(reopened.data[0]["id"])
        return None

    # -- consumption ----------------------------------------------------------

    async def claim(
        self,
        owner: str,
        *,
        lease_ttl: float,
        timeout: float,
    ) -> ClaimedCaptureJob | None:
        """Lease the oldest claimable row to ``owner``, or answer ``None``.

        Args:
            owner: ``<instance>:<pid>:<rand>``, written to ``lease_owner``.
            lease_ttl: Seconds the lease lasts without a heartbeat.
            timeout: Seconds until the row's deadline (the download budget).
        """
        async with self.connection():
            result = await AsyncCaptureJob.backend().execute(
                _CLAIM, (owner, lease_ttl, timeout), options=_RETURNING
            )
            if not result.data:
                return None
            row = result.data[0]
        job = ClaimedCaptureJob(
            id=int(row["id"]),
            kind=str(row["kind"]),
            run_id=int(row["run_id"]),
            job_id=None if row["job_id"] is None else int(row["job_id"]),
            repository_id=int(row["repository_id"]),
            attempts=int(row["attempts"]),
            deadline=row["deadline"],
        )
        logger.info(
            "Claimed capture job %s (%s run=%s job=%s) attempt %s by %s",
            job.id,
            job.kind,
            job.run_id,
            job.job_id,
            job.attempts,
            owner,
        )
        return job

    async def heartbeat(self, job_id: int, owner: str, *, lease_ttl: float) -> bool:
        """Renew one lease. ``False`` means the row is gone or owned by someone else."""
        async with self.connection():
            result = await AsyncCaptureJob.backend().execute(
                _HEARTBEAT, (lease_ttl, job_id, owner), options=_RETURNING
            )
            return bool(result.data)

    async def cancel_requested(self, job_id: int) -> bool:
        """Whether an admin asked this row to stop."""
        async with self.connection():
            result = await AsyncCaptureJob.backend().execute(
                _CANCEL_REQUESTED, (job_id,), options=_SELECT
            )
            rows = result.data or []
            return bool(rows and rows[0]["cancel_requested"])

    async def request_cancel(self, job_id: int) -> bool:
        """Ask a queued or leased row to stop; ``True`` when one matched."""
        async with self.connection():
            result = await AsyncCaptureJob.backend().execute(
                _REQUEST_CANCEL, (job_id,), options=_RETURNING
            )
            return bool(result.data)

    async def finish(
        self,
        job_id: int,
        owner: str,
        *,
        state: str = STATE_DONE,
        reason: str | None = None,
    ) -> bool:
        """Write a terminal state, if ``owner`` still holds the lease."""
        async with self.connection():
            result = await AsyncCaptureJob.backend().execute(
                _FINISH, (state, reason, job_id, owner), options=_RETURNING
            )
            return bool(result.data)

    async def fail(
        self,
        job_id: int,
        owner: str,
        reason: str,
        *,
        max_attempts: int,
        delay: float,
    ) -> str | None:
        """Record a retryable failure: back off, or drop when attempts are spent.

        Returns the new state (``failed`` or ``dropped``), or ``None`` when the
        lease was lost and nothing was written.
        """
        async with self.connection():
            result = await AsyncCaptureJob.backend().execute(
                _FAIL,
                (max_attempts, reason, max_attempts, max(0.0, delay), max_attempts, job_id, owner),
                options=_RETURNING,
            )
            if not result.data:
                return None
            row = result.data[0]
        state = str(row["state"])
        logger.info(
            "Capture job %s attempt %s: %s (%s)",
            job_id,
            row["attempts"],
            reason,
            "dropped" if state == STATE_DROPPED else "will retry",
        )
        return state


__all__ = [
    "CaptureQueueData",
    "ClaimedCaptureJob",
    "KIND_RUN_ARCHIVE",
    "STATE_CANCELLED",
    "STATE_DONE",
]
