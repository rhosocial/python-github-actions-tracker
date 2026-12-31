# src/rhosocial/github_actions_tracker/models/task_event.py
"""The user task's trail: one append-only row per event, sync and async twins.

``ghat_user_tasks`` answers "what is this task now". It cannot answer "what
happened to it": the row that moves ``pending -> completed`` overwrites the
state that produced the move. The trail is written next to the task, never
inside it.

Three rules shape the table, the same ones an append-only confirmation trail
always has:

* **Append-only.** A row records something that happened. A correction is
  another event, not an edit.
* **No foreign key.** Cleanup of old tasks must not erase the record of what
  they did; the token is the join key.
* **No secrets.** ``detail`` holds the small, non-sensitive facts of one event
  (the source, the outcome status, a stable error code), never a credential.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, ClassVar

from rhosocial.activerecord.backend.expression.types import (
    JsonBType,
    TimestampTzType,
    VarCharType,
)
from rhosocial.activerecord.base import UseSqlType
from rhosocial.activerecord.base.field_proxy import FieldProxy
from rhosocial.activerecord.field import IntegerPKMixin
from rhosocial.activerecord.model import ActiveRecord, AsyncActiveRecord

#: The task was created and is waiting for the person.
EVENT_CREATED = "created"
#: The person performed the action (or it was observed to be done).
EVENT_COMPLETED = "completed"
#: The person declined.
EVENT_DECLINED = "declined"
EVENTS: tuple[str, ...] = (EVENT_CREATED, EVENT_COMPLETED, EVENT_DECLINED)


class TaskEvent(IntegerPKMixin, ActiveRecord):
    """One event in a user task's life, synchronous twin."""

    __table_name__ = "ghat_task_events"

    @classmethod
    def table_name(cls) -> str:
        """The table this model maps (declared on the class)."""
        return cls.__table_name__

    c: ClassVar[FieldProxy] = FieldProxy()

    #: The uuid the task URL carries -- the join key, not a foreign key.
    token: Annotated[str, UseSqlType(VarCharType(length=64))]
    #: What happened, as a stable code.
    event: Annotated[str, UseSqlType(VarCharType(length=32))]
    #: When it happened, as the process that recorded it observed it.
    at: Annotated[datetime, UseSqlType(TimestampTzType())]
    #: Who acted, when the event has an actor.
    actor: Annotated[str | None, UseSqlType(VarCharType(length=255))] = None
    #: The subject the task belongs to.
    subject: Annotated[str | None, UseSqlType(VarCharType(length=255))] = None
    #: The small, non-sensitive facts of the event.
    detail: Annotated[dict[str, Any] | None, UseSqlType(JsonBType())] = None


class AsyncTaskEvent(IntegerPKMixin, AsyncActiveRecord):
    """One event in a user task's life, asynchronous twin.

    Behavior-identical to :class:`TaskEvent`; the service uses this twin.
    """

    __table_name__ = "ghat_task_events"

    @classmethod
    def table_name(cls) -> str:
        """The table this model maps (declared on the class)."""
        return cls.__table_name__

    c: ClassVar[FieldProxy] = FieldProxy()

    token: Annotated[str, UseSqlType(VarCharType(length=64))]
    event: Annotated[str, UseSqlType(VarCharType(length=32))]
    at: Annotated[datetime, UseSqlType(TimestampTzType())]
    actor: Annotated[str | None, UseSqlType(VarCharType(length=255))] = None
    subject: Annotated[str | None, UseSqlType(VarCharType(length=255))] = None
    detail: Annotated[dict[str, Any] | None, UseSqlType(JsonBType())] = None


__all__ = [
    "AsyncTaskEvent",
    "EVENT_COMPLETED",
    "EVENT_CREATED",
    "EVENT_DECLINED",
    "EVENTS",
    "TaskEvent",
]
