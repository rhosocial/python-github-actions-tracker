# src/rhosocial/github_actions_tracker/models/delegated_link.py
"""One-time delegated links, persisted so every process sees the same links.

A delegated link is issued by one process (the MCP server hands the model a
URL) and redeemed by another (the Web app shows the form). An in-memory store
cannot bridge that gap, so the record lives in ``ghat_delegated_links`` and the
two processes share it through the database.

The row is deliberately small and opaque:

* ``token`` is an unguessable uuid4 hex -- the URL carries it, and lookup is
  the verification. It is never a signed token, so nothing here is a secret
  that must be protected from the database itself.
* ``payload`` is the link's private fields as JSON (a repository name, for
  example). The Web page reads them; the MCP response never echoes them.
* ``state`` moves ``pending -> redeemed`` exactly once. Redemption is a single
  conditional UPDATE, so racing redeemers resolve in the database rather than
  in application locks -- the project has no unit of work to lean on.

Expiry is not a state: a pending row past ``expires_at`` is reported as
``expired`` by the reader, so no background job has to sweep rows to make the
answer correct.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, ClassVar

from rhosocial.activerecord.base import IdentityAttribute, UseColumnAttributes
from rhosocial.activerecord.base.field_proxy import FieldProxy
from rhosocial.activerecord.model import ActiveRecord, AsyncActiveRecord

#: The link is waiting for its one redemption.
STATE_PENDING = "pending"
#: The link was redeemed; it can never be redeemed again.
STATE_REDEEMED = "redeemed"
#: Derived, never stored: pending but past ``expires_at``.
STATE_EXPIRED = "expired"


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
    #: Opaque JSON fields carried from issue to redemption. ``None`` is only a
    #: declaration default; a stored row always has an object.
    payload: dict[str, Any] | None = None
    #: The reason snapshot: codes, their labels per locale and the catalogue
    #: version, exactly as the service held them at issue time. Absent when the
    #: purpose has no vocabulary.
    reasons: dict[str, Any] | None = None
    state: str = STATE_PENDING
    expires_at: datetime | None = None

    redeemed_at: datetime | None = None

    # ---- behavior -----------------------------------------------------------

    @property
    def is_redeemed(self) -> bool:
        """Whether the link was already used."""
        return self.state == STATE_REDEEMED

    def is_expired(self, now: datetime) -> bool:
        """Whether a still-pending link is past its expiry."""
        return (
            self.state == STATE_PENDING and self.expires_at is not None and self.expires_at <= now
        )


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
    payload: dict[str, Any] | None = None
    #: The reason snapshot: codes, their labels per locale and the catalogue
    #: version, exactly as the service held them at issue time. Absent when the
    #: purpose has no vocabulary.
    reasons: dict[str, Any] | None = None
    state: str = STATE_PENDING
    expires_at: datetime | None = None

    redeemed_at: datetime | None = None

    # ---- behavior -----------------------------------------------------------

    @property
    def is_redeemed(self) -> bool:
        """Whether the link was already used."""
        return self.state == STATE_REDEEMED

    def is_expired(self, now: datetime) -> bool:
        """Whether a still-pending link is past its expiry."""
        return (
            self.state == STATE_PENDING and self.expires_at is not None and self.expires_at <= now
        )


__all__ = [
    "AsyncDelegatedLinkRecord",
    "DelegatedLinkRecord",
    "STATE_EXPIRED",
    "STATE_PENDING",
    "STATE_REDEEMED",
]
