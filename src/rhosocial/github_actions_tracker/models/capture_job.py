# src/rhosocial/github_actions_tracker/models/capture_job.py
"""The capture queue: one row per unit of log-capture work, sync and async twins.

A row is a *request*, not a result. It names a target (a run, or one job of it)
by GitHub ids and the local repository that owns it, and it carries the
bookkeeping a distributed consumer needs: who holds it, until when, how many
times it was tried, and whether an admin asked for it to stop.

Two rules shape the table:

* **No log text, ever.** The payload is ids and state. A log body would make the
  queue grow with the data it exists to fetch, and the fetch is repeatable.
* **One row per target.** ``UNIQUE (kind, run_id, job_id)`` with NULLS NOT
  DISTINCT means a redelivery of the same completion cannot queue a second
  download. A row that was already served is *reopened* for a deliberate retry
  rather than duplicated.

The state machine (:data:`ACTIVE_STATES`, :data:`TERMINAL_STATES`):

    pending -> leased -> done
                      -> failed -> (backoff) -> leased ...
                      -> cancelled
    failed (attempts exhausted) -> dropped
    leased (lease expired, worker crashed) -> leased by another owner

``attempts`` is incremented when a row is claimed, not when it fails, so a
worker that is killed mid-download still counts: otherwise a poison job would be
retried forever.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated, ClassVar

from pydantic import Field
from rhosocial.activerecord.base import IdentityAttribute, UseColumnAttributes
from rhosocial.activerecord.base.field_proxy import FieldProxy
from rhosocial.activerecord.model import ActiveRecord, AsyncActiveRecord
from rhosocial.activerecord.query import ActiveQuery, AsyncActiveQuery

#: What a row asks to be captured. Stable strings: they are stored and compared.
KIND_JOB_LOG = "job_log"
KIND_RUN_ARCHIVE = "run_archive"
KINDS: tuple[str, ...] = (KIND_JOB_LOG, KIND_RUN_ARCHIVE)

#: Lifecycle states. ``failed`` is *active*: it is waiting out its backoff.
STATE_PENDING = "pending"
STATE_LEASED = "leased"
STATE_FAILED = "failed"
STATE_DONE = "done"
STATE_DROPPED = "dropped"
STATE_CANCELLED = "cancelled"
ACTIVE_STATES: tuple[str, ...] = (STATE_PENDING, STATE_LEASED, STATE_FAILED)
TERMINAL_STATES: tuple[str, ...] = (STATE_DONE, STATE_DROPPED, STATE_CANCELLED)
#: Every state, in lifecycle order -- the filter vocabulary of the surfaces.
ALL_STATES: tuple[str, ...] = ACTIVE_STATES + TERMINAL_STATES

#: Terminal reason codes written to ``last_reason``. Stable strings: an
#: operator reads them to decide whether a retry can still succeed.
REASON_CANCELLED = "cancel_requested"
REASON_CREDENTIAL_UNAVAILABLE = "credential_unavailable"
REASON_LEASE_LOST = "lease_lost"
REASON_TIMEOUT = "timeout"
REASON_REPOSITORY_GONE = "repository_gone"
REASON_RUN_GONE = "run_gone"
REASON_JOB_GONE = "job_gone"
REASON_ATTEMPT_UNAVAILABLE = "attempt_unavailable"
REASON_ARCHIVE_UNAVAILABLE = "archive_unavailable"
REASON_PARTIAL_CAPTURE = "partial_capture"
REASON_LOG_UNAVAILABLE = "log_unavailable"
REASON_UNKNOWN_KIND = "unknown_kind"
#: An operator dropped the row from the management surface.
REASON_ADMIN_DROPPED = "admin_dropped"


class CaptureJob(ActiveRecord):
    """One capture request, synchronous twin."""

    __table_name__ = "ghat_capture_jobs"

    @classmethod
    def table_name(cls) -> str:
        """The table this model maps (declared on the class)."""
        return cls.__table_name__

    __primary_key__ = "id"

    c: ClassVar[FieldProxy] = FieldProxy()

    id: Annotated[int | None, UseColumnAttributes(IdentityAttribute(generation="BY DEFAULT"))] = (
        None
    )
    #: ``job_log`` or ``run_archive``.
    kind: str = KIND_RUN_ARCHIVE
    #: GitHub's run id, not a local row id.
    run_id: int = 0
    #: GitHub's job id for a ``job_log`` row; ``None`` for a run-level archive.
    job_id: int | None = None
    #: The local repository row: the address of the service credential.
    repository_id: int = 0
    state: str = STATE_PENDING
    attempts: int = 0
    #: Mirrors the column default: a row is claimable as soon as it exists.
    not_before: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    lease_owner: str | None = None
    lease_expires: datetime | None = None
    heartbeat_at: datetime | None = None
    cancel_requested: bool = False
    deadline: datetime | None = None
    last_reason: str | None = None
    #: Set by the application on insert (the column keeps its database
    #: default for rows written outside the model): the summary measures the
    #: oldest pending wait from it.
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    finished_at: datetime | None = None

    # ---- query domain -------------------------------------------------------

    @classmethod
    def for_target(cls, kind: str, run_id: int, job_id: int | None = None) -> ActiveQuery:
        """Query builder over the one row a target owns.

        ``job_id IS NULL`` is written explicitly: SQL equality against NULL is
        never true, so ``== None`` would match nothing.
        """
        target = cls.c.job_id.is_null() if job_id is None else cls.c.job_id == job_id
        return cls.query().where((cls.c.kind == kind) & (cls.c.run_id == run_id) & target)

    @classmethod
    def active(cls) -> ActiveQuery:
        """Query builder over the rows a consumer could still claim."""
        return cls.query().where(cls.c.state.in_(list(ACTIVE_STATES)))

    @classmethod
    def claimable(cls, now: datetime) -> ActiveQuery:
        """Query builder over the rows a consumer may claim right now.

        A row is claimable when it is due, or when its lease expired: the
        worker that held it crashed and the row is nobody's again.
        """
        return cls.query().where(
            ((cls.c.state.in_([STATE_PENDING, STATE_FAILED])) & (cls.c.not_before <= now))
            | ((cls.c.state == STATE_LEASED) & (cls.c.lease_expires < now))
        )

    @classmethod
    def find_for_target(
        cls, kind: str, run_id: int, job_id: int | None = None
    ) -> CaptureJob | None:
        """The one row a target owns, if it was ever queued."""
        rows = cls.for_target(kind, run_id, job_id).limit(1).all()
        return rows[0] if rows else None

    # ---- behavior -----------------------------------------------------------

    @property
    def is_active(self) -> bool:
        """Whether this row is still someone's to finish."""
        return self.state in ACTIVE_STATES

    @property
    def is_terminal(self) -> bool:
        """Whether this row reached its final state."""
        return self.state in TERMINAL_STATES

    @property
    def target(self) -> tuple[str, int, int | None]:
        """The identity the dedupe key is built from."""
        return (self.kind, self.run_id, self.job_id)


class AsyncCaptureJob(AsyncActiveRecord):
    """One capture request, asynchronous twin.

    Behavior-identical to :class:`CaptureJob`; the service uses this twin.
    """

    __table_name__ = "ghat_capture_jobs"

    @classmethod
    def table_name(cls) -> str:
        """The table this model maps (declared on the class)."""
        return cls.__table_name__

    __primary_key__ = "id"

    c: ClassVar[FieldProxy] = FieldProxy()

    id: Annotated[int | None, UseColumnAttributes(IdentityAttribute(generation="BY DEFAULT"))] = (
        None
    )
    kind: str = KIND_RUN_ARCHIVE
    run_id: int = 0
    job_id: int | None = None
    repository_id: int = 0
    state: str = STATE_PENDING
    attempts: int = 0
    #: Mirrors the column default: a row is claimable as soon as it exists.
    not_before: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    lease_owner: str | None = None
    lease_expires: datetime | None = None
    heartbeat_at: datetime | None = None
    cancel_requested: bool = False
    deadline: datetime | None = None
    last_reason: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    finished_at: datetime | None = None

    # ---- query domain -------------------------------------------------------

    @classmethod
    def for_target(cls, kind: str, run_id: int, job_id: int | None = None) -> AsyncActiveQuery:
        """Query builder over the one row a target owns."""
        target = cls.c.job_id.is_null() if job_id is None else cls.c.job_id == job_id
        return cls.query().where((cls.c.kind == kind) & (cls.c.run_id == run_id) & target)

    @classmethod
    def active(cls) -> AsyncActiveQuery:
        """Query builder over the rows a consumer could still claim."""
        return cls.query().where(cls.c.state.in_(list(ACTIVE_STATES)))

    @classmethod
    def claimable(cls, now: datetime) -> AsyncActiveQuery:
        """Query builder over the rows a consumer may claim right now.

        A row is claimable when it is due, or when its lease expired: the
        worker that held it crashed and the row is nobody's again.
        """
        return cls.query().where(
            ((cls.c.state.in_([STATE_PENDING, STATE_FAILED])) & (cls.c.not_before <= now))
            | ((cls.c.state == STATE_LEASED) & (cls.c.lease_expires < now))
        )

    @classmethod
    async def find_for_target(
        cls, kind: str, run_id: int, job_id: int | None = None
    ) -> AsyncCaptureJob | None:
        """The one row a target owns, if it was ever queued."""
        rows = await cls.for_target(kind, run_id, job_id).limit(1).all()
        return rows[0] if rows else None

    # ---- behavior -----------------------------------------------------------

    @property
    def is_active(self) -> bool:
        """Whether this row is still someone's to finish."""
        return self.state in ACTIVE_STATES

    @property
    def is_terminal(self) -> bool:
        """Whether this row reached its final state."""
        return self.state in TERMINAL_STATES

    @property
    def target(self) -> tuple[str, int, int | None]:
        """The identity the dedupe key is built from."""
        return (self.kind, self.run_id, self.job_id)


__all__ = [
    "ACTIVE_STATES",
    "ALL_STATES",
    "AsyncCaptureJob",
    "CaptureJob",
    "KIND_JOB_LOG",
    "KIND_RUN_ARCHIVE",
    "KINDS",
    "REASON_ARCHIVE_UNAVAILABLE",
    "REASON_ATTEMPT_UNAVAILABLE",
    "REASON_ADMIN_DROPPED",
    "REASON_CANCELLED",
    "REASON_CREDENTIAL_UNAVAILABLE",
    "REASON_JOB_GONE",
    "REASON_LEASE_LOST",
    "REASON_LOG_UNAVAILABLE",
    "REASON_PARTIAL_CAPTURE",
    "REASON_REPOSITORY_GONE",
    "REASON_RUN_GONE",
    "REASON_TIMEOUT",
    "REASON_UNKNOWN_KIND",
    "STATE_CANCELLED",
    "STATE_DONE",
    "STATE_DROPPED",
    "STATE_FAILED",
    "STATE_LEASED",
    "STATE_PENDING",
    "TERMINAL_STATES",
]
