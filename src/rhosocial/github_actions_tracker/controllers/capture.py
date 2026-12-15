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
    REASON_ADMIN_DROPPED,
    STATE_CANCELLED,
    STATE_DONE,
    STATE_DROPPED,
    AsyncCaptureJob,
)
from ..views import CaptureJobView, CaptureQueuePage, CaptureQueueSummary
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

#: One aggregate read for the observability surfaces: the counts a state
#: machine can be in, the oldest pending wait (measured on the database clock,
#: so two hosts that disagree about the time agree about the age), and how many
#: leases have already run out but were not reclaimed yet.
_SUMMARY = """
SELECT
    count(*) AS total,
    count(*) FILTER (WHERE state = 'pending') AS pending,
    count(*) FILTER (WHERE state = 'leased') AS leased,
    count(*) FILTER (WHERE state = 'failed') AS failed,
    count(*) FILTER (WHERE state = 'done') AS done,
    count(*) FILTER (WHERE state = 'dropped') AS dropped,
    count(*) FILTER (WHERE state = 'cancelled') AS cancelled,
    count(*) FILTER (
        WHERE state = 'leased' AND lease_expires IS NOT NULL AND lease_expires < now()
    ) AS expired_leases,
    min(created_at) FILTER (WHERE state = 'pending') AS oldest_pending_at,
    EXTRACT(EPOCH FROM (now() - min(created_at) FILTER (WHERE state = 'pending')))
        AS oldest_pending_age_seconds
FROM ghat_capture_jobs
"""

#: Terminal reasons still present in the queue, grouped. Bounded by the
#: retention window rather than by a separate "recent" cutoff: a row that was
#: cleaned up cannot be counted, which is exactly the "recent" the plan means.
_SUMMARY_REASONS = """
SELECT last_reason, count(*) AS n
FROM ghat_capture_jobs
WHERE state IN ('done', 'dropped', 'cancelled')
  AND last_reason IS NOT NULL
  AND (finished_at IS NULL OR finished_at >= now() - make_interval(days => %s))
GROUP BY last_reason
ORDER BY n DESC, last_reason ASC
"""

#: Re-open one row for a deliberate retry. A leased row is left alone -- it is
#: the worker's until the lease expires or an admin drops it.
_REQUEUE = """
UPDATE ghat_capture_jobs
SET state = 'pending', attempts = 0, not_before = now(),
    lease_owner = NULL, lease_expires = NULL, heartbeat_at = NULL,
    deadline = NULL, last_reason = NULL, finished_at = NULL,
    cancel_requested = FALSE
WHERE id = %s AND state IN ('done', 'dropped', 'cancelled', 'failed', 'pending')
RETURNING id
"""

#: Give up on one row from the management surface. ``cancel_requested`` is set
#: too, so a worker that still holds the lease sees the request at its next
#: heartbeat even before this update's lease clearing reaches it.
_DROP = """
UPDATE ghat_capture_jobs
SET state = 'dropped', finished_at = now(),
    last_reason = COALESCE(last_reason, %s),
    cancel_requested = TRUE,
    lease_owner = NULL, lease_expires = NULL
WHERE id = %s AND state IN ('pending', 'leased', 'failed')
RETURNING id
"""

#: Retention: terminal rows past the window. ``finished_at`` is the only age
#: that matters -- a row still running is never old enough to delete.
_DELETE_FINISHED = """
DELETE FROM ghat_capture_jobs
WHERE state IN ('done', 'dropped', 'cancelled')
  AND finished_at IS NOT NULL
  AND finished_at < now() - make_interval(days => %s)
RETURNING id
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

    # -- observability ---------------------------------------------------------

    async def summary(self) -> CaptureQueueSummary:
        """The queue in one read: per-state counts, the oldest wait, reasons.

        The surfaces (MCP ``ci_status``/``capture_status``, REST, Web) all show
        this object, so they cannot disagree about what is in the queue. Nothing
        here is log text or a credential: the queue never stores either.
        """
        async with self.connection():
            backend = AsyncCaptureJob.backend()
            result = await backend.execute(_SUMMARY, (), options=_SELECT)
            rows = result.data or []
            reasons = await backend.execute(
                _SUMMARY_REASONS, (max(0, self._settings.retention_days),), options=_SELECT
            )
        row = rows[0] if rows else {}
        return CaptureQueueSummary(
            total=int(row.get("total") or 0),
            pending=int(row.get("pending") or 0),
            leased=int(row.get("leased") or 0),
            failed=int(row.get("failed") or 0),
            done=int(row.get("done") or 0),
            dropped=int(row.get("dropped") or 0),
            cancelled=int(row.get("cancelled") or 0),
            expired_leases=int(row.get("expired_leases") or 0),
            oldest_pending_at=row.get("oldest_pending_at"),
            oldest_pending_age_seconds=(
                None
                if row.get("oldest_pending_age_seconds") is None
                else float(row["oldest_pending_age_seconds"])
            ),
            terminal_reasons={
                str(item["last_reason"]): int(item["n"]) for item in (reasons.data or [])
            },
        )

    async def page(
        self,
        *,
        state: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> CaptureQueuePage:
        """One page of rows, newest first, with the total the filter matched.

        ``state=None`` is every state. The bound is applied here rather than in
        each adapter so no surface can ask for an unbounded page.
        """
        limit = max(1, min(limit, 200))
        offset = max(0, offset)
        async with self.connection():
            query = AsyncCaptureJob.query()
            if state is not None:
                query = query.where(AsyncCaptureJob.c.state == state)
            total = await query.count()
            rows = (
                await query.order_by((AsyncCaptureJob.c.id, "DESC"))
                .limit(limit)
                .offset(offset)
                .all()
            )
        return CaptureQueuePage(
            items=[
                CaptureJobView(**{name: getattr(row, name) for name in CaptureJobView.model_fields})
                for row in rows
            ],
            total=total,
            limit=limit,
            offset=offset,
            state=state,
        )

    # -- management ------------------------------------------------------------

    async def requeue(self, job_id: int) -> bool:
        """Re-open one row for a deliberate retry; ``False`` when none matched.

        Clears the lease, the attempt count and any cancel request: the row is
        exactly as new. A leased row is not touched -- the worker holding it is
        the authority until the lease expires, at which point it is claimable
        again anyway; an admin who wants it gone now drops it instead.
        """
        async with self.connection():
            result = await AsyncCaptureJob.backend().execute(
                _REQUEUE, (job_id,), options=_RETURNING
            )
            return bool(result.data)

    async def drop(self, job_id: int) -> bool:
        """Give up on one row from the management surface.

        ``cancel_requested`` is set along with the terminal state, so a worker
        that still holds the lease is stopped at its next heartbeat even if it
        has not read the cleared lease yet. Already terminal rows answer
        ``False``: dropping a finished row changes nothing.
        """
        async with self.connection():
            result = await AsyncCaptureJob.backend().execute(
                _DROP, (REASON_ADMIN_DROPPED, job_id), options=_RETURNING
            )
            return bool(result.data)

    async def purge_finished(self, older_than_days: int) -> int:
        """Delete terminal rows finished before the retention window; return how many.

        Only ``finished_at`` is compared, and only terminal states are deleted:
        a row that is still being worked on has no finished timestamp and is
        never removed by retention.
        """
        days = max(0, older_than_days)
        async with self.connection():
            result = await AsyncCaptureJob.backend().execute(
                _DELETE_FINISHED, (days,), options=_RETURNING
            )
            return len(result.data or [])


__all__ = [
    "CaptureQueueData",
    "ClaimedCaptureJob",
    "KIND_RUN_ARCHIVE",
    "STATE_CANCELLED",
    "STATE_DONE",
]
