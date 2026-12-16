# src/rhosocial/github_actions_tracker/controllers/delegated.py
"""The database-backed delegated-link store, written entirely with the ORM.

The framework defines the contract (:class:`AsyncDelegatedLinkStore`) and a
process-local implementation for tests. A real deployment splits the two ends
of a link across processes -- the MCP server issues it, the Web app redeems it
-- so the tracker implements the contract over ``ghat_delegated_links``.

Two properties are worth naming:

* **Single use is the database's decision.** Redemption is one conditional
  bulk update (``update_all`` on a query narrowed to the pending, unexpired,
  subject-matching row); it reports the affected rows, so racing redeemers
  cannot both win. No application lock and no unit of work is involved.
* **Usages stay in memory.** A usage entry (TTL, target action, parameter
  mapping, subject binding) is code, registered at assembly time by every
  process alike. Only the link *records* need to be shared.

The private ``payload`` never crosses the MCP channel: it is written when the
link is issued and read by the Web page that redeems it.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from rhosocial.agentplane.security.delegated.base import (
    DelegatedLink,
    Delegation,
    DelegationReasons,
    UsageEntry,
    resolve_reasons,
)

from ..models.delegated_link import (
    STATE_EXPIRED,
    STATE_PENDING,
    STATE_REDEEMED,
    AsyncDelegatedLinkRecord,
)
from .mixins import DatabaseConnectionMixin


def _now() -> datetime:
    return datetime.now(timezone.utc)


class DatabaseDelegatedLinkStore(DatabaseConnectionMixin):
    """Delegated links persisted in the tracker's own database.

    One instance per process is expected; the rows are what the processes
    share, not the instances.
    """

    def __init__(
        self,
        *,
        database=None,
        base_url: str = "",
        endpoint: str = "/auth/delegated",
        usages: Iterable[UsageEntry] = (),
        **kwargs: Any,
    ) -> None:
        super().__init__(database=database, **kwargs)
        self._usages: dict[str, UsageEntry] = {entry.purpose: entry for entry in usages}
        self._base_url = base_url.rstrip("/")
        self._endpoint = endpoint.rstrip("/")

    # -- usage registry (code-owned, identical in every process) --------------

    async def register_usage(self, entry: UsageEntry) -> None:
        """Register a purpose; the last registration of a name wins."""
        self._usages[entry.purpose] = entry

    async def get_usage(self, purpose: str) -> UsageEntry | None:
        """The registered usage for ``purpose``, if any."""
        return self._usages.get(purpose)

    async def list_usages(self) -> tuple[UsageEntry, ...]:
        """Every registered purpose, for the catalogue read."""
        return tuple(self._usages.values())

    # -- links ----------------------------------------------------------------

    async def issue(
        self,
        *,
        purpose: str,
        ttl_seconds: int | None = None,
        subject: str | None = None,
        reason_codes: Sequence[str] | None = None,
        **fields: Any,
    ) -> DelegatedLink:
        """Persist a new link and return its public projection.

        ``reason_codes`` are validated against the purpose's closed vocabulary
        before anything is written; the labels are snapshotted next to them so
        the page shows what the service decided, not what the model typed.
        ``fields`` must be JSON-serializable: they are stored as the link's
        opaque payload and handed back on redemption.
        """
        entry = self._usages.get(purpose)
        if entry is None:
            raise ValueError(f"unregistered purpose: {purpose}")
        reasons = resolve_reasons(entry, reason_codes)
        ttl = ttl_seconds if ttl_seconds is not None else entry.ttl_seconds
        token = uuid.uuid4().hex
        expires = _now() + timedelta(seconds=ttl)
        async with self.connection():
            record = AsyncDelegatedLinkRecord(
                token=token,
                purpose=purpose,
                subject=subject,
                payload=dict(fields),
                reasons=(
                    {
                        "codes": list(reasons.codes),
                        "labels": {code: dict(names) for code, names in reasons.labels.items()},
                        "version": reasons.version,
                    }
                    if reasons is not None
                    else None
                ),
                state=STATE_PENDING,
                expires_at=expires,
            )
            await record.save()
        return DelegatedLink(
            uuid=token,
            url=f"{self._base_url}{self._endpoint}/{token}",
            expires_at=expires,
        )

    async def check(self, token: str, *, subject: str | None = None) -> Delegation | None:
        """The pending, unexpired link, if it may be shown to ``subject``."""
        async with self.connection():
            record = await AsyncDelegatedLinkRecord.find_one(
                AsyncDelegatedLinkRecord.c.token == token
            )
        return self._delegation(record, subject)

    async def redeem(self, token: str, *, subject: str | None = None) -> Delegation | None:
        """Consume the link exactly once and return it.

        The row is read first to learn its purpose and to apply the subject
        binding, then the update repeats every condition -- pending, unexpired,
        and the subject when the usage binds one -- so a link cannot be
        redeemed twice, or by the wrong person between the two statements.
        Losing the race answers ``None``, same as an expired or unknown link.
        """
        now = _now()
        async with self.connection():
            record = await AsyncDelegatedLinkRecord.find_one(
                AsyncDelegatedLinkRecord.c.token == token
            )
            delegation = self._delegation(record, subject, now=now)
            if delegation is None:
                return None
            query = AsyncDelegatedLinkRecord.query().where(
                (AsyncDelegatedLinkRecord.c.token == token)
                & (AsyncDelegatedLinkRecord.c.state == STATE_PENDING)
                & (AsyncDelegatedLinkRecord.c.expires_at > now)
            )
            if delegation.usage is not None and delegation.usage.subject_binding:
                query = query.where(AsyncDelegatedLinkRecord.c.subject == subject)
            affected = await query.update_all({"state": STATE_REDEEMED, "redeemed_at": now})
        return delegation if affected == 1 else None

    async def state(self, token: str) -> str | None:
        """``pending`` / ``redeemed`` / ``expired``, or ``None`` when unknown."""
        async with self.connection():
            record = await AsyncDelegatedLinkRecord.find_one(
                AsyncDelegatedLinkRecord.c.token == token
            )
        if record is None:
            return None
        if record.is_expired(_now()):
            return STATE_EXPIRED
        return str(record.state)

    # -- mapping --------------------------------------------------------------

    def _delegation(
        self,
        record: AsyncDelegatedLinkRecord | None,
        subject: str | None,
        *,
        now: datetime | None = None,
    ) -> Delegation | None:
        """Map a row to a :class:`Delegation`, applying the subject binding.

        A pending row past its expiry maps to ``None`` even though the state
        column still says ``pending``: expiry is derived, not stored.
        """
        if record is None:
            return None
        if record.is_expired(now or _now()):
            return None
        entry = self._usages.get(str(record.purpose))
        if entry is None:
            return None
        if entry.subject_binding and (subject is None or subject != record.subject):
            return None
        payload = record.payload
        return Delegation(
            uuid=str(record.token),
            purpose=str(record.purpose),
            fields=dict(payload) if isinstance(payload, dict) else {},
            subject=record.subject,
            usage=entry,
            expires_at=record.expires_at,
            reasons=_reasons(record),
        )


class LateBoundDelegatedLinkStore:
    """A delegated-link store that binds to the MCP process's pool on first use.

    ``serve mcp`` cannot construct the database-backed store at assembly time:
    the MCP SDK owns the lifespan, and the pool is opened inside it. The tools
    are mounted before that, so they hold this proxy; :meth:`bind` replaces it
    with the real store once the container exists. Binding borrows the process
    pool -- it never opens a second one.

    A call before binding is a wiring bug, not an expected state: it raises
    instead of silently using an in-memory store that no Web process could see.
    """

    def __init__(
        self,
        *,
        base_url: str = "",
        endpoint: str = "/auth/delegated",
        usages: Iterable[UsageEntry] = (),
    ) -> None:
        self._base_url = base_url
        self._endpoint = endpoint
        self._usages: dict[str, UsageEntry] = {entry.purpose: entry for entry in usages}
        self._inner: DatabaseDelegatedLinkStore | None = None

    @property
    def bound(self) -> bool:
        """Whether the process database has been attached yet."""
        return self._inner is not None

    def bind(self, database: Any) -> None:
        """Attach the live database; idempotent, and never reopens a pool."""
        if self._inner is not None:
            return
        self._inner = DatabaseDelegatedLinkStore(
            database=database,
            base_url=self._base_url,
            endpoint=self._endpoint,
            usages=self._usages.values(),
        )

    def _store(self) -> DatabaseDelegatedLinkStore:
        if self._inner is None:
            raise RuntimeError(
                "the delegated store was used before the MCP process bound its database"
            )
        return self._inner

    async def register_usage(self, entry: UsageEntry) -> None:
        self._usages[entry.purpose] = entry
        if self._inner is not None:
            await self._inner.register_usage(entry)

    async def get_usage(self, purpose: str) -> UsageEntry | None:
        return self._usages.get(purpose)

    async def list_usages(self) -> tuple[UsageEntry, ...]:
        return tuple(self._usages.values())

    async def issue(
        self,
        *,
        purpose: str,
        ttl_seconds: int | None = None,
        subject: str | None = None,
        reason_codes: Sequence[str] | None = None,
        **fields: Any,
    ) -> DelegatedLink:
        return await self._store().issue(
            purpose=purpose,
            ttl_seconds=ttl_seconds,
            subject=subject,
            reason_codes=reason_codes,
            **fields,
        )

    async def check(self, token: str, *, subject: str | None = None) -> Delegation | None:
        return await self._store().check(token, subject=subject)

    async def redeem(self, token: str, *, subject: str | None = None) -> Delegation | None:
        return await self._store().redeem(token, subject=subject)

    async def state(self, token: str) -> str | None:
        return await self._store().state(token)


def _reasons(record: AsyncDelegatedLinkRecord) -> DelegationReasons | None:
    """The reason snapshot stored with a row, if it has one."""
    snapshot = record.reasons
    if not isinstance(snapshot, dict) or not snapshot.get("codes"):
        return None
    labels = snapshot.get("labels")
    return DelegationReasons(
        codes=tuple(str(code) for code in snapshot["codes"]),
        labels=(
            {str(code): dict(names) for code, names in labels.items()}
            if isinstance(labels, dict)
            else {}
        ),
        version=int(snapshot.get("version") or 0),
    )


__all__ = ["DatabaseDelegatedLinkStore", "LateBoundDelegatedLinkStore"]
