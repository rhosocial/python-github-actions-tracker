# src/rhosocial/github_actions_tracker/models/delegated_link.py
"""One-time delegated links, persisted so every process sees the same links.

A delegated link is issued by one process (the MCP server hands the model a
URL) and handled by another (the Web app shows the form). An in-memory store
cannot bridge that gap, so the record lives in ``ghat_delegated_links`` and the
two processes share it through the database.

The row is deliberately small and opaque:

* ``token`` is an unguessable uuid4 hex -- the URL carries it, and lookup is
  the verification. It is never a signed token, so nothing here is a secret
  that must be protected from the database itself.
* ``payload`` is the link's private fields as JSON (a repository name, for
  example). The Web page reads them; the MCP response never echoes them.
* ``approved_params`` is what the approver confirmed, and
  ``approved_params_digest`` pins it: execution compares against the digest,
  not against whatever the caller sends afterwards.

The state machine (the constants below) is the link's contract:

    pending  -> approved -> executed -> completed
             -> denied                  -> failed
             -> cancelled
    approved -> cancelled

Only ``pending`` is decidable (:data:`DECIDABLE_STATES`), and a decision is
one conditional UPDATE, so racing deciders resolve in the database rather than
in application locks -- the project has no unit of work to lean on.
``executions`` / ``max_executions`` bound what the grant may do: one decision
can authorise more than one execution, which is why ``executed`` is not
terminal.

Expiry is still not a stored state. A pending row past ``expires_at`` and an
approved row past ``grant_expires_at`` read as ``expired`` through
:meth:`effective_state`, so no background job has to sweep rows to make the
answer correct. ``redeemed`` is the value the first version of this table
wrote; it is still read, and it reports as ``expired``: the redemption it
recorded has consumed the link, so nothing may act on it again.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, ClassVar

from rhosocial.activerecord.base import IdentityAttribute, UseColumnAttributes
from rhosocial.activerecord.base.field_proxy import FieldProxy
from rhosocial.activerecord.model import ActiveRecord, AsyncActiveRecord

#: The link is waiting for a decision.
STATE_PENDING = "pending"
#: A decision granted the action; the grant may still be executed.
STATE_APPROVED = "approved"
#: A decision refused the action. Terminal.
STATE_DENIED = "denied"
#: One execution of the approved grant finished; the grant may run again.
STATE_EXECUTED = "executed"
#: The grant is used up. Terminal.
STATE_COMPLETED = "completed"
#: An execution failed. Terminal: a retry is a new link, not a re-run here.
STATE_FAILED = "failed"
#: A decider or an operator withdrew the link. Terminal.
STATE_CANCELLED = "cancelled"
#: Derived, never stored: a pending or approved link past its expiry.
STATE_EXPIRED = "expired"

#: Every state this table stores. ``expired`` is absent on purpose: it is
#: derived from the clocks, never written.
STATES: tuple[str, ...] = (
    STATE_PENDING,
    STATE_APPROVED,
    STATE_DENIED,
    STATE_EXECUTED,
    STATE_COMPLETED,
    STATE_FAILED,
    STATE_CANCELLED,
)
#: The states a decision may be taken in.
DECIDABLE_STATES: frozenset[str] = frozenset({STATE_PENDING})
#: The states nothing may move out of.
TERMINAL_STATES: frozenset[str] = frozenset(
    {STATE_DENIED, STATE_EXPIRED, STATE_COMPLETED, STATE_FAILED, STATE_CANCELLED}
)


class DelegatedLinkRecord(ActiveRecord):
    """One delegated link, synchronous twin."""

    __table_name__ = "ghat_delegated_links"

    @classmethod
    def table_name(cls) -> str:
        """The table this model maps (declared on the class)."""
        return cls.__table_name__

    __primary_key__ = "id"

    c: ClassVar[FieldProxy] = FieldProxy()

    id: Annotated[int | None, UseColumnAttributes(IdentityAttribute(generation="BY DEFAULT"))] = (
        None
    )
    #: The uuid the URL carries; unique.
    token: str = ""
    #: The registered use the link was issued for.
    purpose: str = ""
    #: The subject the link is bound to, when the usage binds one.
    subject: str | None = None
    #: ``once`` or ``session_window``; see the framework's UsageEntry.
    mode: str = "once"
    #: For ``session_window``: uses allowed in the window. None = unlimited.
    max_uses: int | None = None
    #: Uses claimed so far (session_window only).
    uses: int = 0
    #: When an operator revoked the link; no further use or decision.
    revoked_at: datetime | None = None
    #: Opaque JSON fields carried from issue to decision. ``None`` is only a
    #: declaration default; a stored row always has an object.
    payload: dict[str, Any] | None = None
    #: The reason snapshot: codes, their labels per locale and the catalogue
    #: version, exactly as the service held them at issue time. Absent when the
    #: purpose has no vocabulary.
    reasons: dict[str, Any] | None = None
    state: str = STATE_PENDING
    expires_at: datetime | None = None

    #: Who asked for the action, as the identity the issuing process resolved.
    requester: str | None = None
    #: The decision taken: ``approved``, ``denied`` or ``cancelled``. Not the
    #: lifecycle state -- an approved link's decision stays ``approved`` while
    #: its state moves through ``executed`` and ``completed``.
    decision: str | None = None
    decided_at: datetime | None = None
    #: Who decided, as the identity the deciding process resolved.
    decided_subject: str | None = None
    #: The confirmed parameters, as the approver saw them.
    approved_params: dict[str, Any] | None = None
    #: Digest of :attr:`approved_params`, written with them. Execution compares
    #: this value, so a later payload edit cannot change what was approved.
    approved_params_digest: str | None = None
    #: When the grant stops being executable. Distinct from ``expires_at``,
    #: which bounds the decision window.
    grant_expires_at: datetime | None = None
    #: Executions used so far, and the ceiling for this grant.
    executions: int = 0
    max_executions: int = 1
    executed_at: datetime | None = None
    #: When the link reached a terminal state.
    finished_at: datetime | None = None
    #: The stable failure code of a failed execution -- never free text.
    error_code: str | None = None
    #: The server's explanation for ``error_code``. It is a snapshot, bounded,
    #: and never contains a token, a secret or an exception trace.
    error_message: str | None = None
    #: How the result is exposed: ``none``, ``inline`` or ``link``.
    result_mode: str = "none"
    #: The result itself, when the mode carries one.
    result_payload: dict[str, Any] | None = None
    #: When the stored result stops being readable.
    result_expires_at: datetime | None = None
    result_viewed_at: datetime | None = None
    cancelled_at: datetime | None = None
    #: The MCP conversation a URL elicitation for this link was actually
    #: delivered on: written only after the host answered, and never rewritten.
    #: It is what entitles that one conversation to a completion notification.
    elicitation_session: str | None = None
    #: When that conversation was told the interaction ended. At most one
    #: notification per link, claimed by a conditional update; a notification
    #: failure is not retried, because no business state depends on it.
    elicitation_notified_at: datetime | None = None

    # ---- behavior -----------------------------------------------------------

    @property
    def is_terminal(self) -> bool:
        """Whether the stored state is one nothing may leave."""
        return self.state in TERMINAL_STATES

    def is_link_expired(self, now: datetime) -> bool:
        """Whether a still-pending link is past its decision window."""
        return (
            self.state == STATE_PENDING and self.expires_at is not None and self.expires_at <= now
        )

    def is_grant_expired(self, now: datetime) -> bool:
        """Whether an approved grant is past the time it may be executed in."""
        return (
            self.state == STATE_APPROVED
            and self.grant_expires_at is not None
            and self.grant_expires_at <= now
        )

    def effective_state(self, now: datetime) -> str:
        """The state to report, with expiry derived and legacy values mapped.

        ``pending`` past ``expires_at`` and ``approved`` past
        ``grant_expires_at`` are ``expired``; a value this table no longer
        writes (``redeemed``, or anything unrecognised) is also ``expired``,
        because a link whose state cannot be interpreted must not be acted on.
        """
        if self.state not in STATES:
            return STATE_EXPIRED
        if self.is_link_expired(now) or self.is_grant_expired(now):
            return STATE_EXPIRED
        return self.state


class AsyncDelegatedLinkRecord(AsyncActiveRecord):
    """One delegated link, asynchronous twin.

    Behavior-identical to :class:`DelegatedLinkRecord`; the service uses this
    twin.
    """

    __table_name__ = "ghat_delegated_links"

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
    purpose: str = ""
    subject: str | None = None
    #: ``once`` or ``session_window``; see the framework's UsageEntry.
    mode: str = "once"
    #: For ``session_window``: uses allowed in the window. None = unlimited.
    max_uses: int | None = None
    #: Uses claimed so far (session_window only).
    uses: int = 0
    #: When an operator revoked the link; no further use or decision.
    revoked_at: datetime | None = None
    payload: dict[str, Any] | None = None
    #: The reason snapshot: codes, their labels per locale and the catalogue
    #: version, exactly as the service held them at issue time. Absent when the
    #: purpose has no vocabulary.
    reasons: dict[str, Any] | None = None
    state: str = STATE_PENDING
    expires_at: datetime | None = None

    requester: str | None = None
    decision: str | None = None
    decided_at: datetime | None = None
    decided_subject: str | None = None
    approved_params: dict[str, Any] | None = None
    approved_params_digest: str | None = None
    grant_expires_at: datetime | None = None
    executions: int = 0
    max_executions: int = 1
    executed_at: datetime | None = None
    finished_at: datetime | None = None
    error_code: str | None = None
    error_message: str | None = None
    result_mode: str = "none"
    result_payload: dict[str, Any] | None = None
    result_expires_at: datetime | None = None
    result_viewed_at: datetime | None = None
    cancelled_at: datetime | None = None
    #: The MCP conversation a URL elicitation for this link was actually
    #: delivered on: written only after the host answered, and never rewritten.
    #: It is what entitles that one conversation to a completion notification.
    elicitation_session: str | None = None
    #: When that conversation was told the interaction ended. At most one
    #: notification per link, claimed by a conditional update; a notification
    #: failure is not retried, because no business state depends on it.
    elicitation_notified_at: datetime | None = None

    # ---- behavior -----------------------------------------------------------

    @property
    def is_terminal(self) -> bool:
        """Whether the stored state is one nothing may leave."""
        return self.state in TERMINAL_STATES

    def is_link_expired(self, now: datetime) -> bool:
        """Whether a still-pending link is past its decision window."""
        return (
            self.state == STATE_PENDING and self.expires_at is not None and self.expires_at <= now
        )

    def is_grant_expired(self, now: datetime) -> bool:
        """Whether an approved grant is past the time it may be executed in."""
        return (
            self.state == STATE_APPROVED
            and self.grant_expires_at is not None
            and self.grant_expires_at <= now
        )

    def is_expired(self, now: datetime) -> bool:
        """Deprecated alias for :meth:`is_link_expired`."""
        return self.is_link_expired(now)

    def effective_state(self, now: datetime) -> str:
        """The state to report, with expiry derived and legacy values mapped."""
        if self.state not in STATES:
            return STATE_EXPIRED
        if self.is_link_expired(now) or self.is_grant_expired(now):
            return STATE_EXPIRED
        return self.state


__all__ = [
    "DECIDABLE_STATES",
    "AsyncDelegatedLinkRecord",
    "DelegatedLinkRecord",
    "STATE_APPROVED",
    "STATE_CANCELLED",
    "STATE_COMPLETED",
    "STATE_DENIED",
    "STATE_EXECUTED",
    "STATE_EXPIRED",
    "STATE_FAILED",
    "STATE_PENDING",
    "STATES",
    "TERMINAL_STATES",
]
