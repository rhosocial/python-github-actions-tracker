# src/rhosocial/github_actions_tracker/models/delegation_event.py
"""The delegated-link trail: one append-only row per event, sync and async twins.

``ghat_delegated_links`` answers "what is this link now". It cannot answer
"what happened to it": a row that moves ``pending -> approved -> executed``
overwrites the facts that produced each move, and a failed execution overwrites
the parameters that were approved. The trail is that missing history, written
next to the link rather than inside it.

Three rules shape the table:

* **Append-only.** A row records something that happened. There is no update
  path and no delete path: a correction is another event, not an edit.
* **No foreign key to the link.** Cleanup of dead links must not erase the
  record of what they did, and the trail is read after the link is gone. The
  token is the join key, and it is carried verbatim.
* **No secrets.** ``detail`` holds the small, non-sensitive facts of one event
  (the decision, the reason codes, an execution outcome), never a credential or
  a payload the link never exposed.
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
from rhosocial.activerecord.field import DefaultTimestampMixin, IntegerPKMixin
from rhosocial.activerecord.model import ActiveRecord, AsyncActiveRecord


class DelegationEvent(IntegerPKMixin, DefaultTimestampMixin, ActiveRecord):
    """One event in a delegated link's life, synchronous twin."""

    __table_name__ = "ghat_delegation_events"

    @classmethod
    def table_name(cls) -> str:
        """The table this model maps (declared on the class)."""
        return cls.__table_name__

    c: ClassVar[FieldProxy] = FieldProxy()

    #: The uuid the link's URL carried -- the join key, not a foreign key.
    token: Annotated[str, UseSqlType(VarCharType(length=64))]
    #: What happened, as a stable code (``issued``, ``approved`` ...).
    event: Annotated[str, UseSqlType(VarCharType(length=32))]
    #: When it happened, as the process that recorded it observed it.
    at: Annotated[datetime, UseSqlType(TimestampTzType())]
    #: Who acted, when the event has an actor.
    actor: Annotated[str | None, UseSqlType(VarCharType(length=255))] = None
    #: The identity the action was taken against or by, when it has one.
    subject: Annotated[str | None, UseSqlType(VarCharType(length=255))] = None
    #: The small, non-sensitive facts of the event.
    detail: Annotated[dict[str, Any] | None, UseSqlType(JsonBType())] = None


class AsyncDelegationEvent(IntegerPKMixin, DefaultTimestampMixin, AsyncActiveRecord):
    """One event in a delegated link's life, asynchronous twin.

    Behavior-identical to :class:`DelegationEvent`; the service uses this twin.
    """

    __table_name__ = "ghat_delegation_events"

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
    "AsyncDelegationEvent",
    "DelegationEvent",
]
