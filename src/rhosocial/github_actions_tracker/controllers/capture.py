# src/rhosocial/github_actions_tracker/controllers/capture.py
"""The rows behind the capture queue, expressed through the ORM.

One method per operation a producer, a consumer or an admin surface needs.
The queue is shared by processes, so every state transition is written as a
*conditional* update: the query names the state the caller believes the row is
in, and the affected-row count says whether it won. That is the project's
replacement for a lock or a unit of work -- one statement is atomic on its own,
and losing the race is an ordinary answer (``False`` / ``None``), not an error.

Claiming is optimistic for the same reason: read the oldest claimable rows,
then try to update each one under the same "still claimable" predicate. The
first update that reports one row is ours; the rest are already taken. It is
the ORM-expressible equivalent of ``FOR UPDATE SKIP LOCKED`` without holding a
lock across two statements.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from rhosocial.activerecord.backend.errors import IntegrityError
from rhosocial.activerecord.backend.expression.functions import count as count_

from ..config import CaptureSettings
from ..models.capture_job import (
    ACTIVE_STATES,
    KIND_RUN_ARCHIVE,
    REASON_ADMIN_DROPPED,
    STATE_CANCELLED,
    STATE_DONE,
    STATE_DROPPED,
    STATE_FAILED,
    STATE_LEASED,
    STATE_PENDING,
    TERMINAL_STATES,
    AsyncCaptureJob,
)
from ..views import CaptureJobView, CaptureQueuePage, CaptureQueueSummary
from .mixins import DatabaseConnectionMixin

logger = logging.getLogger(__name__)

#: How many claimable rows one claim looks at before giving up. Claiming is
#: optimistic (see the module docstring): a lost race moves to the next
#: candidate, so this bounds the work of one claim under contention.
_CLAIM_CANDIDATES = 5


def _now() -> datetime:
    """One clock for every timestamp this module writes or compares."""
    return datetime.now(timezone.utc)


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
        now = _now()
        cutoff = now - timedelta(seconds=freshness)
        async with self.connection():
            row = await AsyncCaptureJob.find_for_target(kind, run_id, job_id)
            if row is None:
                job = AsyncCaptureJob(
                    kind=kind,
                    run_id=run_id,
                    job_id=job_id,
                    repository_id=repository_id,
                    state=STATE_PENDING,
                    not_before=now,
                )
                try:
                    await job.save()
                    return job.id
                except IntegrityError:
                    # A concurrent delivery inserted the same target first.
                    # The unique key is the arbiter; the reopen path decides
                    # whether the row needs anything.
                    row = await AsyncCaptureJob.find_for_target(kind, run_id, job_id)
                    if row is None:
                        return None
            if row.state in ACTIVE_STATES:
                return None
            if row.state == STATE_DONE and row.finished_at is not None:
                if row.finished_at > cutoff:
                    return None
            # Give a terminal row a new life -- but only if it is still the
            # row this read saw, and only a finished target older than the
            # freshness window. The conditional update is the guard.
            affected = (
                await AsyncCaptureJob.for_target(kind, run_id, job_id)
                .where(
                    AsyncCaptureJob.c.state.in_(list(TERMINAL_STATES))
                    & (
                        (AsyncCaptureJob.c.state != STATE_DONE)
                        | AsyncCaptureJob.c.finished_at.is_null()
                        | (AsyncCaptureJob.c.finished_at <= cutoff)
                    )
                )
                .update_all(
                    {
                        "state": STATE_PENDING,
                        "attempts": 0,
                        "not_before": now,
                        "lease_owner": None,
                        "lease_expires": None,
                        "heartbeat_at": None,
                        "deadline": None,
                        "last_reason": None,
                        "finished_at": None,
                        "cancel_requested": False,
                        "repository_id": repository_id,
                    }
                )
            )
            if affected != 1:
                return None
            logger.info(
                "Reopened capture job %s for %s run=%s job=%s",
                row.id,
                kind,
                run_id,
                job_id,
            )
            return row.id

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
        now = _now()
        lease_expires = now + timedelta(seconds=lease_ttl)
        deadline = now + timedelta(seconds=timeout)
        async with self.connection():
            candidates = (
                await AsyncCaptureJob.claimable(now)
                .order_by(
                    (AsyncCaptureJob.c.not_before, "ASC"),
                    (AsyncCaptureJob.c.id, "ASC"),
                )
                .limit(_CLAIM_CANDIDATES)
                .all()
            )
            for candidate in candidates:
                if candidate.id is None:
                    continue
                # ``attempts`` increments on claim, so a worker killed
                # mid-download still counts against the retry limit. The
                # predicate repeats "claimable" so a row taken between the
                # read and this update is skipped, not stolen.
                affected = (
                    await AsyncCaptureJob.claimable(now)
                    .where(AsyncCaptureJob.c.id == candidate.id)
                    .update_all(
                        {
                            "state": STATE_LEASED,
                            "lease_owner": owner,
                            "lease_expires": lease_expires,
                            "heartbeat_at": now,
                            "deadline": deadline,
                            "attempts": candidate.attempts + 1,
                            "last_reason": None,
                        }
                    )
                )
                if affected != 1:
                    continue
                job = ClaimedCaptureJob(
                    id=candidate.id,
                    kind=candidate.kind,
                    run_id=candidate.run_id,
                    job_id=candidate.job_id,
                    repository_id=candidate.repository_id,
                    attempts=candidate.attempts + 1,
                    deadline=deadline,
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
        return None

    async def heartbeat(self, job_id: int, owner: str, *, lease_ttl: float) -> bool:
        """Renew one lease. ``False`` means the row is gone or owned by someone else."""
        now = _now()
        async with self.connection():
            affected = (
                await AsyncCaptureJob.query()
                .where((AsyncCaptureJob.c.id == job_id) & (AsyncCaptureJob.c.lease_owner == owner))
                .update_all(
                    {
                        "lease_expires": now + timedelta(seconds=lease_ttl),
                        "heartbeat_at": now,
                    }
                )
            )
        return affected == 1

    async def cancel_requested(self, job_id: int) -> bool:
        """Whether an admin asked this row to stop."""
        async with self.connection():
            row = await AsyncCaptureJob.find_one(AsyncCaptureJob.c.id == job_id)
        return bool(row is not None and row.cancel_requested)

    async def request_cancel(self, job_id: int) -> bool:
        """Ask a queued or leased row to stop; ``True`` when one matched."""
        async with self.connection():
            affected = (
                await AsyncCaptureJob.query()
                .where(
                    (AsyncCaptureJob.c.id == job_id)
                    & AsyncCaptureJob.c.state.in_(list(ACTIVE_STATES))
                )
                .update_all({"cancel_requested": True})
            )
        return affected == 1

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
            affected = (
                await AsyncCaptureJob.query()
                .where((AsyncCaptureJob.c.id == job_id) & (AsyncCaptureJob.c.lease_owner == owner))
                .update_all(
                    {
                        "state": state,
                        "finished_at": _now(),
                        "last_reason": reason,
                        "lease_owner": None,
                        "lease_expires": None,
                    }
                )
            )
        return affected == 1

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
        now = _now()
        async with self.connection():
            row = await AsyncCaptureJob.find_one(AsyncCaptureJob.c.id == job_id)
            if row is None or row.lease_owner != owner:
                return None
            dropped = row.attempts >= max_attempts
            values = {
                "state": STATE_DROPPED if dropped else STATE_FAILED,
                "last_reason": reason,
                "lease_owner": None,
                "lease_expires": None,
            }
            if dropped:
                values["finished_at"] = now
            else:
                values["not_before"] = now + timedelta(seconds=max(0.0, delay))
            # The attempts count in the predicate keeps two writers from
            # disagreeing about which attempt this was.
            affected = (
                await AsyncCaptureJob.query()
                .where(
                    (AsyncCaptureJob.c.id == job_id)
                    & (AsyncCaptureJob.c.lease_owner == owner)
                    & (AsyncCaptureJob.c.attempts == row.attempts)
                )
                .update_all(values)
            )
        if affected != 1:
            return None
        state = str(values["state"])
        logger.info(
            "Capture job %s attempt %s: %s (%s)",
            job_id,
            row.attempts,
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

        The oldest wait is measured against the application clock. Both ends of
        the comparison are UTC timestamps written by this service; a host whose
        clock is off by minutes reports a wait off by minutes, which is the
        honest bound of not asking the database for ``now()``.
        """
        now = _now()
        cutoff = now - timedelta(days=max(0, self._settings.retention_days))
        async with self.connection():
            by_state: dict[str, int] = {}
            for state in (STATE_PENDING, STATE_LEASED, STATE_FAILED, *TERMINAL_STATES):
                by_state[state] = (
                    await AsyncCaptureJob.query().where(AsyncCaptureJob.c.state == state).count()
                )
            expired = (
                await AsyncCaptureJob.query()
                .where(
                    (AsyncCaptureJob.c.state == STATE_LEASED)
                    & (AsyncCaptureJob.c.lease_expires < now)
                )
                .count()
            )
            oldest = (
                await AsyncCaptureJob.query()
                .where(AsyncCaptureJob.c.state == STATE_PENDING)
                .order_by((AsyncCaptureJob.c.created_at, "ASC"))
                .limit(1)
                .all()
            )
            dialect = AsyncCaptureJob.backend().dialect
            reasons = (
                await AsyncCaptureJob.query()
                .where(
                    AsyncCaptureJob.c.state.in_(list(TERMINAL_STATES))
                    & AsyncCaptureJob.c.last_reason.is_not_null()
                    & (
                        AsyncCaptureJob.c.finished_at.is_null()
                        | (AsyncCaptureJob.c.finished_at >= cutoff)
                    )
                )
                .group_by(AsyncCaptureJob.c.last_reason)
                .select(
                    AsyncCaptureJob.c.last_reason,
                    count_(dialect, AsyncCaptureJob.c.id, alias="n"),
                )
                .aggregate()
            )
        oldest_at = oldest[0].created_at if oldest else None
        return CaptureQueueSummary(
            total=sum(by_state.values()),
            pending=by_state[STATE_PENDING],
            leased=by_state[STATE_LEASED],
            failed=by_state[STATE_FAILED],
            done=by_state[STATE_DONE],
            dropped=by_state[STATE_DROPPED],
            cancelled=by_state[STATE_CANCELLED],
            expired_leases=expired,
            oldest_pending_at=oldest_at,
            oldest_pending_age_seconds=(
                None if oldest_at is None else max(0.0, (now - oldest_at).total_seconds())
            ),
            terminal_reasons={str(item["last_reason"]): int(item["n"]) for item in (reasons or [])},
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
            affected = (
                await AsyncCaptureJob.query()
                .where(
                    (AsyncCaptureJob.c.id == job_id)
                    & AsyncCaptureJob.c.state.in_(
                        [
                            STATE_DONE,
                            STATE_DROPPED,
                            STATE_CANCELLED,
                            STATE_FAILED,
                            STATE_PENDING,
                        ]
                    )
                )
                .update_all(
                    {
                        "state": STATE_PENDING,
                        "attempts": 0,
                        "not_before": _now(),
                        "lease_owner": None,
                        "lease_expires": None,
                        "heartbeat_at": None,
                        "deadline": None,
                        "last_reason": None,
                        "finished_at": None,
                        "cancel_requested": False,
                    }
                )
            )
        return affected == 1

    async def drop(self, job_id: int) -> bool:
        """Give up on one row from the management surface.

        ``cancel_requested`` is set along with the terminal state, so a worker
        that still holds the lease is stopped at its next heartbeat even if it
        has not read the cleared lease yet. Already terminal rows answer
        ``False``: dropping a finished row changes nothing.
        """
        async with self.connection():
            row = await AsyncCaptureJob.find_one(AsyncCaptureJob.c.id == job_id)
            if row is None or row.state not in ACTIVE_STATES:
                return False
            affected = (
                await AsyncCaptureJob.query()
                .where(
                    (AsyncCaptureJob.c.id == job_id)
                    & AsyncCaptureJob.c.state.in_(list(ACTIVE_STATES))
                )
                .update_all(
                    {
                        "state": STATE_DROPPED,
                        "finished_at": _now(),
                        # The reason a row already carries is preserved.
                        "last_reason": row.last_reason or REASON_ADMIN_DROPPED,
                        "cancel_requested": True,
                        "lease_owner": None,
                        "lease_expires": None,
                    }
                )
            )
        return affected == 1

    async def purge_finished(self, older_than_days: int) -> int:
        """Delete terminal rows finished before the retention window; return how many.

        Only ``finished_at`` is compared, and only terminal states are deleted:
        a row that is still being worked on has no finished timestamp and is
        never removed by retention.
        """
        cutoff = _now() - timedelta(days=max(0, older_than_days))
        async with self.connection():
            return (
                await AsyncCaptureJob.query()
                .where(
                    AsyncCaptureJob.c.state.in_(list(TERMINAL_STATES))
                    & AsyncCaptureJob.c.finished_at.is_not_null()
                    & (AsyncCaptureJob.c.finished_at < cutoff)
                )
                .delete_all()
            )


__all__ = [
    "CaptureQueueData",
    "ClaimedCaptureJob",
    "KIND_RUN_ARCHIVE",
    "STATE_CANCELLED",
    "STATE_DONE",
]
