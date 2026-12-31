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

A deleted identity leaves a row in ``ghat_user_tombstones`` instead of a user:
the same pair hashed one way, so a later token for the same person cannot make
:class:`~rhosocial.github_actions_tracker.controllers.directory.UserDirectoryController`
recreate the account. Re-registration is not automatic; an operator has to
remove the tombstone deliberately. The fingerprint is deterministic (a lookup
must compute it again), so it prevents resurrection without promising
anonymity against someone who already knows the pair.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Annotated, ClassVar

from pydantic import field_validator
from rhosocial.activerecord.base import IdentityAttribute, UseColumnAttributes
from rhosocial.activerecord.base.field_proxy import FieldProxy
from rhosocial.activerecord.field.timestamp import DefaultTimestampMixin, UtcTimestampMixin
from rhosocial.activerecord.model import ActiveRecord, AsyncActiveRecord

#: The column width of both identity halves, declared in
#: ``models/impl/postgres/model.py``.
MAX_IDENTITY_LENGTH = 255


class _TombstoneIdentity:
    """The one-way identity hash both tombstone twins compute the same way.

    A class, not a free function: the models are the layer that owns what a
    tombstone means, and the fingerprint is part of that meaning -- a lookup has
    to compute it again, so it must be reachable from the row class, not from
    an adapter.
    """

    #: Domain separation for the digest, so it cannot collide with a bare hash
    #: of one half computed for another purpose.
    _TOMBSTONE_PREFIX = "rhosocial.ghat.tombstone.v1"

    @classmethod
    def fingerprint(cls, issuer: str, subject: str) -> str:
        """Return the stable one-way fingerprint stored in a tombstone."""
        material = f"{cls._TOMBSTONE_PREFIX}\0{issuer}\0{subject}"
        return hashlib.sha256(material.encode("utf-8")).hexdigest()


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


class GhatUserTombstone(_TombstoneIdentity, UtcTimestampMixin, DefaultTimestampMixin, ActiveRecord):
    """A deleted identity that must not be registered again, sync twin.

    It deliberately stores no user id, token or subject: only the one-way
    fingerprint of the pair and its timestamps. The row exists to answer one
    question -- "was this identity deleted?" -- and nothing else.
    """

    __table_name__ = "ghat_user_tombstones"

    @classmethod
    def table_name(cls) -> str:
        """The table this model maps (declared on the class)."""
        return cls.__table_name__

    __primary_key__ = "id"

    c: ClassVar[FieldProxy] = FieldProxy()

    id: Annotated[int | None, UseColumnAttributes(IdentityAttribute(generation="BY DEFAULT"))] = (
        None
    )
    #: SHA-256 of ``(issuer, subject)``; unique, so one deletion is one row.
    identity_hash: str = ""

    @classmethod
    def find_by_identity(cls, issuer: str, subject: str) -> GhatUserTombstone | None:
        """Return the tombstone of this pair, or ``None``."""
        return cls.find_one(cls.c.identity_hash == cls.fingerprint(issuer, subject))


class AsyncGhatUserTombstone(
    _TombstoneIdentity, UtcTimestampMixin, DefaultTimestampMixin, AsyncActiveRecord
):
    """A deleted identity that must not be registered again, async twin.

    Behavior-identical to :class:`GhatUserTombstone`; the service uses this
    twin.
    """

    __table_name__ = "ghat_user_tombstones"

    @classmethod
    def table_name(cls) -> str:
        """The table this model maps (declared on the class)."""
        return cls.__table_name__

    __primary_key__ = "id"

    c: ClassVar[FieldProxy] = FieldProxy()

    id: Annotated[int | None, UseColumnAttributes(IdentityAttribute(generation="BY DEFAULT"))] = (
        None
    )
    identity_hash: str = ""

    @classmethod
    async def find_by_identity(cls, issuer: str, subject: str) -> AsyncGhatUserTombstone | None:
        """Return the tombstone of this pair, or ``None``."""
        return await cls.find_one(cls.c.identity_hash == cls.fingerprint(issuer, subject))


__all__ = [
    "MAX_IDENTITY_LENGTH",
    "AsyncGhatUser",
    "AsyncGhatUserTombstone",
    "GhatUser",
    "GhatUserTombstone",
]
