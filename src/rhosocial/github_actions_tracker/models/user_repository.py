# src/rhosocial/github_actions_tracker/models/user_repository.py
"""Per-user access to a repository: the join table, sync and async twins.

A repository is a global fact -- one ``ghat_repositories`` row, however many
people use it -- so "who may operate on it" cannot be a column of that row.
This model is that relation instead: one row per ``(user, repository)`` pair,
unique on the pair. Registering adds a row, unregistering removes only that
user's row, and the repository (with its webhook secret and CI history) stays.

That split is deliberate and load-bearing:

* a second user registering the same repository creates a second row here,
  never a second repository row;
* a webhook delivery is processed whether or not anyone registered the
  repository -- tracking and per-user access are different questions, and this
  table answers only the second one;
* re-registering after an unregister finds the same repository row again, so
  nothing was lost in between.

``UNIQUE(user_id, repository_id)`` is the race referee: two concurrent
registrations of one pair insert once, and the loser recovers by re-reading
(``find_one_or_create``). ``registered_at`` is the row's only time -- access is
a fact that begins, never a mutable record -- so there is no update path.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Annotated, ClassVar

from pydantic import Field
from rhosocial.activerecord.base import IdentityAttribute, UseColumnAttributes
from rhosocial.activerecord.base.field_proxy import FieldProxy
from rhosocial.activerecord.field.timestamp import UtcTimestampMixin
from rhosocial.activerecord.model import ActiveRecord, AsyncActiveRecord
from rhosocial.activerecord.query import ActiveQuery, AsyncActiveQuery

from .validators import IdentityMixin

logger = logging.getLogger(__name__)


def _now() -> datetime:
    """The registration instant, UTC.

    Generated in Python like every other timestamp in this project: the column
    default is the database's fallback, not the value the model reads back.
    """
    return datetime.now(timezone.utc)


class UserRepository(IdentityMixin, UtcTimestampMixin, ActiveRecord):
    """One user's access to one repository, synchronous twin."""

    __table_name__ = "ghat_user_repositories"

    @classmethod
    def table_name(cls) -> str:
        """The table this model maps (declared on the class)."""
        return cls.__table_name__

    __primary_key__ = "id"

    c: ClassVar[FieldProxy] = FieldProxy()

    id: Annotated[int | None, UseColumnAttributes(IdentityAttribute(generation="BY DEFAULT"))] = (
        None
    )
    user_id: int = 0
    repository_id: int = 0
    registered_at: datetime = Field(default_factory=_now)

    # ---- query domain -------------------------------------------------------

    @classmethod
    def find_for(cls, user_id: int, repository_id: int) -> UserRepository | None:
        """Return this user's access row for a repository, or ``None``."""
        return cls.find_one((cls.c.user_id == user_id) & (cls.c.repository_id == repository_id))

    @classmethod
    def for_user(cls, user_id: int) -> ActiveQuery:
        """Query builder over one user's registered repositories."""
        return cls.query().where(cls.c.user_id == user_id)

    @classmethod
    def is_registered(cls, user_id: int, repository_id: int) -> bool:
        """Whether the user may operate on the repository."""
        return cls.find_for(user_id, repository_id) is not None

    @classmethod
    def repository_ids_for(cls, user_id: int) -> list[int]:
        """The repository ids one user registered, in registration order."""
        rows = cls.for_user(user_id).select(cls.c.repository_id).order_by((cls.c.id, "ASC")).all()
        return [row.repository_id for row in rows]

    @classmethod
    def count_for_repository(cls, repository_id: int) -> int:
        """How many users registered one repository."""
        return cls.query().where(cls.c.repository_id == repository_id).count()

    # ---- behavior -------------------------------------------------------------

    @classmethod
    def register(cls, user_id: int, repository_id: int) -> tuple[UserRepository, bool]:
        """Grant access, idempotently; returns ``(row, created)``."""
        row, created = cls.find_one_or_create(user_id=user_id, repository_id=repository_id)
        if created:
            logger.info("User %s registered repository %s", user_id, repository_id)
        return row, created

    @classmethod
    def unregister(cls, user_id: int, repository_id: int) -> bool:
        """Revoke access, idempotently; ``True`` when a row existed."""
        removed = bool(
            cls.query()
            .where((cls.c.user_id == user_id) & (cls.c.repository_id == repository_id))
            .delete_all()
        )
        if removed:
            logger.info("User %s unregistered repository %s", user_id, repository_id)
        return removed


class AsyncUserRepository(IdentityMixin, UtcTimestampMixin, AsyncActiveRecord):
    """One user's access to one repository, asynchronous twin.

    Behavior-identical to :class:`UserRepository`; the service uses this twin.
    """

    __table_name__ = "ghat_user_repositories"

    @classmethod
    def table_name(cls) -> str:
        """The table this model maps (declared on the class)."""
        return cls.__table_name__

    __primary_key__ = "id"

    c: ClassVar[FieldProxy] = FieldProxy()

    id: Annotated[int | None, UseColumnAttributes(IdentityAttribute(generation="BY DEFAULT"))] = (
        None
    )
    user_id: int = 0
    repository_id: int = 0
    registered_at: datetime = Field(default_factory=_now)

    # ---- query domain -------------------------------------------------------

    @classmethod
    async def find_for(cls, user_id: int, repository_id: int) -> AsyncUserRepository | None:
        """Return this user's access row for a repository, or ``None``."""
        return await cls.find_one(
            (cls.c.user_id == user_id) & (cls.c.repository_id == repository_id)
        )

    @classmethod
    def for_user(cls, user_id: int) -> AsyncActiveQuery:
        """Query builder over one user's registered repositories."""
        return cls.query().where(cls.c.user_id == user_id)

    @classmethod
    async def is_registered(cls, user_id: int, repository_id: int) -> bool:
        """Whether the user may operate on the repository."""
        return await cls.find_for(user_id, repository_id) is not None

    @classmethod
    async def repository_ids_for(cls, user_id: int) -> list[int]:
        """The repository ids one user registered, in registration order."""
        rows = (
            await cls.for_user(user_id)
            .select(cls.c.repository_id)
            .order_by((cls.c.id, "ASC"))
            .all()
        )
        return [row.repository_id for row in rows]

    @classmethod
    async def count_for_repository(cls, repository_id: int) -> int:
        """How many users registered one repository."""
        return await cls.query().where(cls.c.repository_id == repository_id).count()

    # ---- behavior -------------------------------------------------------------

    @classmethod
    async def register(cls, user_id: int, repository_id: int) -> tuple[AsyncUserRepository, bool]:
        """Grant access, idempotently; returns ``(row, created)``."""
        row, created = await cls.find_one_or_create(user_id=user_id, repository_id=repository_id)
        if created:
            logger.info("User %s registered repository %s", user_id, repository_id)
        return row, created

    @classmethod
    async def unregister(cls, user_id: int, repository_id: int) -> bool:
        """Revoke access, idempotently; ``True`` when a row existed."""
        removed = bool(
            await cls.query()
            .where((cls.c.user_id == user_id) & (cls.c.repository_id == repository_id))
            .delete_all()
        )
        if removed:
            logger.info("User %s unregistered repository %s", user_id, repository_id)
        return removed


__all__ = ["AsyncUserRepository", "UserRepository"]
