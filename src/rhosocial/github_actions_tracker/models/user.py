# src/rhosocial/github_actions_tracker/models/user.py
"""The local user directory: one row per stable identity, sync and async twins.

An OAuth identity is the pair ``(issuer, subject)`` -- ``iss`` and ``sub`` from a
verified token. Neither half is optional: the same ``sub`` at two issuers is two
different people (``iss`` is part of the identity, not a display field), and a
token without a subject is not a person at all.

The row exists so that a user who revokes the client and authorizes again -- a
new token string, the same ``sub`` -- is recognised as the same person. The
token itself is never stored or keyed on here: it is short-lived by design,
while the pair outlives it.

``disabled_at`` is a nullable timestamp rather than a boolean: "not a user any
more" is an event with a time, and a resolver still answers with the row -- what
a disabled identity may do is the caller's decision, not a lookup's.
``UNIQUE(issuer, subject)`` is the race referee: two concurrent first sightings
insert once, and the loser recovers by re-reading.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, ClassVar

from pydantic import field_validator
from rhosocial.activerecord.base import IdentityAttribute, UseColumnAttributes
from rhosocial.activerecord.base.field_proxy import FieldProxy
from rhosocial.activerecord.field.timestamp import DefaultTimestampMixin, UtcTimestampMixin
from rhosocial.activerecord.model import ActiveRecord, AsyncActiveRecord

#: The column width of both identity halves, declared in ``schema/model.py``.
MAX_IDENTITY_LENGTH = 255


class _UserValues:
    """Checks every user row shares, whichever twin stores it."""

    @field_validator("issuer", "subject")
    @classmethod
    def _identity_part(cls, value: str) -> str:
        """An identity half is a non-empty, bounded string.

        Empty is refused here rather than by the database: ``("", "")`` would
        otherwise become one shared row for every unkeyed caller, which is the
        exact opposite of what this table is for.
        """
        if not value:
            raise ValueError("an identity part cannot be empty")
        if len(value) > MAX_IDENTITY_LENGTH:
            raise ValueError(f"an identity part is at most {MAX_IDENTITY_LENGTH} characters")
        return value


class GhatUser(_UserValues, UtcTimestampMixin, DefaultTimestampMixin, ActiveRecord):
    """A person known to this deployment by ``(issuer, subject)``, sync twin."""

    __table_name__ = "ghat_users"

    @classmethod
    def table_name(cls) -> str:
        """The table this model maps (declared on the class)."""
        return cls.__table_name__

    __primary_key__ = "id"

    c: ClassVar[FieldProxy] = FieldProxy()

    id: Annotated[int | None, UseColumnAttributes(IdentityAttribute(generation="BY DEFAULT"))] = (
        None
    )
    #: The authorization server that signed the token (``iss``).
    issuer: str = ""
    #: The identity at that issuer (``sub``).
    subject: str = ""
    #: When this user was disabled, or ``None`` while they are active.
    disabled_at: datetime | None = None

    @property
    def is_disabled(self) -> bool:
        """Whether this user has been disabled."""
        return self.disabled_at is not None

    @classmethod
    def find_by_identity(cls, issuer: str, subject: str) -> GhatUser | None:
        """Return the user registered for this pair, or ``None``."""
        return cls.find_one((cls.c.issuer == issuer) & (cls.c.subject == subject))


class AsyncGhatUser(_UserValues, UtcTimestampMixin, DefaultTimestampMixin, AsyncActiveRecord):
    """A person known to this deployment by ``(issuer, subject)``, async twin.

    Behavior-identical to :class:`GhatUser`; the service uses this twin.
    """

    __table_name__ = "ghat_users"

    @classmethod
    def table_name(cls) -> str:
        """The table this model maps (declared on the class)."""
        return cls.__table_name__

    __primary_key__ = "id"

    c: ClassVar[FieldProxy] = FieldProxy()

    id: Annotated[int | None, UseColumnAttributes(IdentityAttribute(generation="BY DEFAULT"))] = (
        None
    )
    issuer: str = ""
    subject: str = ""
    disabled_at: datetime | None = None

    @property
    def is_disabled(self) -> bool:
        """Whether this user has been disabled."""
        return self.disabled_at is not None

    @classmethod
    async def find_by_identity(cls, issuer: str, subject: str) -> AsyncGhatUser | None:
        """Return the user registered for this pair, or ``None``."""
        return await cls.find_one((cls.c.issuer == issuer) & (cls.c.subject == subject))


__all__ = ["MAX_IDENTITY_LENGTH", "AsyncGhatUser", "GhatUser"]
