# src/rhosocial/github_actions_tracker/models/delegated_use.py
"""One use of a ``session_window`` delegated link.

A windowed link is not redeemed once; each visit claims a use and records it
here. The row answers "who did what, with which parameters, and how did it
end", which the link row itself cannot: the link only knows how many uses were
consumed.

``token`` is deliberately not a foreign key. Deleting an expired link must not
erase the record of what its holder did, and the link table is swept on a short
cadence while this trail is kept for audit.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, ClassVar

from rhosocial.activerecord.base import IdentityAttribute, UseColumnAttributes
from rhosocial.activerecord.base.field_proxy import FieldProxy
from rhosocial.activerecord.model import ActiveRecord, AsyncActiveRecord

#: A use that was claimed but has not reported an outcome yet.
USE_STARTED = "started"
#: The action ran to completion.
USE_COMPLETED = "completed"
#: The action failed; ``error_code`` / ``error_message`` say why.
USE_FAILED = "failed"
USE_STATES: tuple[str, ...] = (USE_STARTED, USE_COMPLETED, USE_FAILED)


class DelegatedLinkUseRecord(ActiveRecord):
    """One use row, synchronous twin."""

    __table_name__ = "ghat_delegated_link_uses"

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
    action: str = ""
    params_digest: str = ""
    state: str = USE_STARTED
    error_code: str | None = None
    error_message: str | None = None
    created_at: datetime | None = None
    finished_at: datetime | None = None


class AsyncDelegatedLinkUseRecord(AsyncActiveRecord):
    """One use row, asynchronous twin: same fields, same queries."""

    __table_name__ = "ghat_delegated_link_uses"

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
    action: str = ""
    params_digest: str = ""
    state: str = USE_STARTED
    error_code: str | None = None
    error_message: str | None = None
    created_at: datetime | None = None
    finished_at: datetime | None = None
