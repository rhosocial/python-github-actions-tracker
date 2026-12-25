# src/rhosocial/github_actions_tracker/models/user_task.py
"""One HITL task: an agent asks a person to do exactly one thing.

A task is not a capability. It carries no grant, no token authority and no
secret: the row names an action, a read-only target, the agent's stated reason
and a deadline. The person performs the action in their own browser session on
the Web surface; the row then records the terminal state, which is what the
agent reads back.

The state machine is intentionally small::

    pending -> completed   (outcome.status = succeeded | failed)
            -> declined
            -> expired     (derived, never stored)

``expired`` is derived from ``expires_at`` in :meth:`effective_state`, so no
sweeper has to make the answer correct. Failure is not a state: the action ran
and the outcome says how it ended.

Two keys matter beyond the URL token:

* ``target_key`` is the normalised target (``owner/name`` lower-cased for a
  repository, the credential alias for a PAT). It is what the user sees and what
  de-duplication compares.
* ``active_key`` equals ``target_key`` while the task is pending and is NULL once
  it is terminal. The table's ``UNIQUE(subject, active_key)`` therefore means
  "at most one pending task per subject per target" -- a register and an
  unregister of the same repository cannot both be waiting, and Postgres allows
  the many NULLs that finished tasks leave behind.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, ClassVar

from rhosocial.activerecord.base import IdentityAttribute, UseColumnAttributes
from rhosocial.activerecord.base.field_proxy import FieldProxy
from rhosocial.activerecord.model import ActiveRecord, AsyncActiveRecord

#: The person has not acted yet; the only state in which the page may submit.
STATE_PENDING = "pending"
#: The action ran (or was observed to have run elsewhere). Terminal.
STATE_COMPLETED = "completed"
#: The person said no. Terminal.
STATE_DECLINED = "declined"
#: Derived from ``expires_at``; never written.
STATE_EXPIRED = "expired"

#: Every state this table stores. ``expired`` is absent on purpose.
STORED_STATES: tuple[str, ...] = (STATE_PENDING, STATE_COMPLETED, STATE_DECLINED)
#: The states nothing may move out of.
TERMINAL_STATES: frozenset[str] = frozenset({STATE_COMPLETED, STATE_DECLINED, STATE_EXPIRED})

#: Who carried the action out: someone submitted the page, or the postcondition
#: was already true when the task was polled (done by CLI or another page).
SOURCE_EXECUTED = "executed"
SOURCE_OBSERVED = "observed"
SOURCES: tuple[str, ...] = (SOURCE_EXECUTED, SOURCE_OBSERVED)

#: ``outcome.status`` values. The task is over either way; this says how.
OUTCOME_SUCCEEDED = "succeeded"
OUTCOME_FAILED = "failed"
OUTCOME_STATUSES: tuple[str, ...] = (OUTCOME_SUCCEEDED, OUTCOME_FAILED)


class UserTask(ActiveRecord):
    """One HITL task, synchronous twin."""

    __table_name__ = "ghat_user_tasks"

    @classmethod
    def table_name(cls) -> str:
        """The table this model maps (declared on the class)."""
        return cls.__table_name__

    __primary_key__ = "id"

    c: ClassVar[FieldProxy] = FieldProxy()

    id: Annotated[int | None, UseColumnAttributes(IdentityAttribute(generation="BY DEFAULT"))] = (
        None
    )
    #: The uuid the task URL carries; unique, never reused.
    token: str = ""
    #: The subject the task belongs to, as its issuing credential resolved it.
    subject: str = ""
    #: One of the task-enabled actions, e.g. ``pat_add`` or ``repo_register``.
    action_id: str = ""
    #: The read-only target fields the page shows (repository, alias, ...).
    target: dict[str, Any] | None = None
    #: Normalised target used for display and de-duplication.
    target_key: str = ""
    #: Equals ``target_key`` while pending, NULL once terminal (see module doc).
    active_key: str | None = None
    #: The agent's stated reason; shown verbatim, bounded and escaped.
    intent: str = ""
    state: str = STATE_PENDING
    #: executed | observed, written with the terminal state.
    source: str | None = None
    #: outcome.status = succeeded | failed, plus a stable error_code/message.
    outcome: dict[str, Any] | None = None
    created_at: datetime | None = None
    expires_at: datetime | None = None
    completed_at: datetime | None = None
    completed_by: str | None = None
    declined_at: datetime | None = None
    declined_by: str | None = None

    # ---- behavior -----------------------------------------------------------

    @property
    def is_terminal(self) -> bool:
        """Whether the stored state is one nothing may leave."""
        return self.state in TERMINAL_STATES

    def is_expired(self, now: datetime) -> bool:
        """Whether a still-pending task is past its deadline."""
        return (
            self.state == STATE_PENDING and self.expires_at is not None and self.expires_at <= now
        )

    def effective_state(self, now: datetime) -> str:
        """The state to report, with expiry derived.

        An unknown stored value reads as ``expired``: a task whose state cannot
        be interpreted must not be acted on.
        """
        if self.state not in STORED_STATES:
            return STATE_EXPIRED
        if self.is_expired(now):
            return STATE_EXPIRED
        return self.state


class AsyncUserTask(AsyncActiveRecord):
    """One HITL task, asynchronous twin (behavior-identical to the sync one)."""

    __table_name__ = "ghat_user_tasks"

    @classmethod
    def table_name(cls) -> str:
        """The table this model maps (declared on the class)."""
        return cls.__table_name__

    __primary_key__ = "id"

    c: ClassVar[FieldProxy] = FieldProxy()

    id: Annotated[int | None, UseColumnAttributes(IdentityAttribute(generation="BY DEFAULT"))] = (
        None
    )
    token: str = ""
    subject: str = ""
    action_id: str = ""
    target: dict[str, Any] | None = None
    target_key: str = ""
    active_key: str | None = None
    intent: str = ""
    state: str = STATE_PENDING
    source: str | None = None
    outcome: dict[str, Any] | None = None
    created_at: datetime | None = None
    expires_at: datetime | None = None
    completed_at: datetime | None = None
    completed_by: str | None = None
    declined_at: datetime | None = None
    declined_by: str | None = None

    # ---- behavior -----------------------------------------------------------

    @property
    def is_terminal(self) -> bool:
        """Whether the stored state is one nothing may leave."""
        return self.state in TERMINAL_STATES

    def is_expired(self, now: datetime) -> bool:
        """Whether a still-pending task is past its deadline."""
        return (
            self.state == STATE_PENDING and self.expires_at is not None and self.expires_at <= now
        )

    def effective_state(self, now: datetime) -> str:
        """The state to report, with expiry derived."""
        if self.state not in STORED_STATES:
            return STATE_EXPIRED
        if self.is_expired(now):
            return STATE_EXPIRED
        return self.state


__all__ = [
    "AsyncUserTask",
    "OUTCOME_FAILED",
    "OUTCOME_STATUSES",
    "OUTCOME_SUCCEEDED",
    "SOURCES",
    "SOURCE_EXECUTED",
    "SOURCE_OBSERVED",
    "STATE_COMPLETED",
    "STATE_DECLINED",
    "STATE_EXPIRED",
    "STATE_PENDING",
    "STORED_STATES",
    "TERMINAL_STATES",
    "UserTask",
]
