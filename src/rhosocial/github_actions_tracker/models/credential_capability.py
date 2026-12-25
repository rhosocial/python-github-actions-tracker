# src/rhosocial/github_actions_tracker/models/credential_capability.py
"""Per-repository credential capability: the probe result as a fact.

A PAT's Actions permission is repository scoped. The credential row keeps the
last probe's answer for display, but a trigger gate must answer "write on
*this* repository", not "write somewhere". This table is that answer: one row
per ``(credential, repository)`` pair, written when a probe actually ran there.

A missing row is **unknown**, not false: nobody measured it. That is why the
model has no default and the reader must distinguish `None` (no row) from a row
whose ``can_write_actions`` is false.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, ClassVar

from rhosocial.activerecord.base import IdentityAttribute, UseColumnAttributes
from rhosocial.activerecord.base.field_proxy import FieldProxy
from rhosocial.activerecord.field.timestamp import UtcTimestampMixin
from rhosocial.activerecord.model import ActiveRecord, AsyncActiveRecord
from rhosocial.activerecord.query import ActiveQuery, AsyncActiveQuery

from .validators import IdentityMixin

__all__ = ["AsyncCredentialRepositoryCapability", "CredentialRepositoryCapability"]


class CredentialRepositoryCapability(
    IdentityMixin, UtcTimestampMixin, ActiveRecord
):
    """One credential's measured permission on one repository, sync twin."""

    __table_name__ = "ghat_credential_repository_capabilities"

    @classmethod
    def table_name(cls) -> str:
        """The table this model maps (declared on the class)."""
        return cls.__table_name__

    __primary_key__ = "id"

    c: ClassVar[FieldProxy] = FieldProxy()

    id: Annotated[int | None, UseColumnAttributes(IdentityAttribute(generation="BY DEFAULT"))] = (
        None
    )
    credential_id: int = 0
    repository_id: int = 0
    can_read_actions: bool | None = None
    can_write_actions: bool | None = None
    can_manage_webhooks: bool | None = None
    probed_at: datetime | None = None

    # ---- query domain -------------------------------------------------------

    @classmethod
    def find_for(
        cls, credential_id: int, repository_id: int
    ) -> CredentialRepositoryCapability | None:
        """Return the measured row for the pair, or ``None`` when unknown."""
        return cls.find_one(
            (cls.c.credential_id == credential_id)
            & (cls.c.repository_id == repository_id)
        )

    @classmethod
    def for_credential(cls, credential_id: int) -> ActiveQuery:
        """Query builder over one credential's measured repositories."""
        return cls.query().where(cls.c.credential_id == credential_id)

    # ---- behavior -----------------------------------------------------------

    @classmethod
    def record(
        cls,
        credential_id: int,
        repository_id: int,
        *,
        can_read_actions: bool | None,
        can_write_actions: bool | None,
        can_manage_webhooks: bool | None,
        probed_at: datetime | None,
    ) -> CredentialRepositoryCapability:
        """Write the measured answer for the pair, idempotently."""
        row, _created = cls.find_one_or_create(
            credential_id=credential_id, repository_id=repository_id
        )
        row.can_read_actions = can_read_actions
        row.can_write_actions = can_write_actions
        row.can_manage_webhooks = can_manage_webhooks
        row.probed_at = probed_at
        row.save()
        return row


class AsyncCredentialRepositoryCapability(
    IdentityMixin, UtcTimestampMixin, AsyncActiveRecord
):
    """One credential's measured permission on one repository, async twin."""

    __table_name__ = "ghat_credential_repository_capabilities"

    @classmethod
    def table_name(cls) -> str:
        """The table this model maps (declared on the class)."""
        return cls.__table_name__

    __primary_key__ = "id"

    c: ClassVar[FieldProxy] = FieldProxy()

    id: Annotated[int | None, UseColumnAttributes(IdentityAttribute(generation="BY DEFAULT"))] = (
        None
    )
    credential_id: int = 0
    repository_id: int = 0
    can_read_actions: bool | None = None
    can_write_actions: bool | None = None
    can_manage_webhooks: bool | None = None
    probed_at: datetime | None = None

    # ---- query domain -------------------------------------------------------

    @classmethod
    async def find_for(
        cls, credential_id: int, repository_id: int
    ) -> AsyncCredentialRepositoryCapability | None:
        """Return the measured row for the pair, or ``None`` when unknown."""
        return await cls.find_one(
            (cls.c.credential_id == credential_id)
            & (cls.c.repository_id == repository_id)
        )

    @classmethod
    def for_credential(cls, credential_id: int) -> AsyncActiveQuery:
        """Query builder over one credential's measured repositories."""
        return cls.query().where(cls.c.credential_id == credential_id)

    # ---- behavior -----------------------------------------------------------

    @classmethod
    async def record(
        cls,
        credential_id: int,
        repository_id: int,
        *,
        can_read_actions: bool | None,
        can_write_actions: bool | None,
        can_manage_webhooks: bool | None,
        probed_at: datetime | None,
    ) -> AsyncCredentialRepositoryCapability:
        """Write the measured answer for the pair, idempotently."""
        row, _created = await cls.find_one_or_create(
            credential_id=credential_id, repository_id=repository_id
        )
        row.can_read_actions = can_read_actions
        row.can_write_actions = can_write_actions
        row.can_manage_webhooks = can_manage_webhooks
        row.probed_at = probed_at
        await row.save()
        return row
