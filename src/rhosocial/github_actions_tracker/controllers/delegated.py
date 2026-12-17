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
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from rhosocial.agentplane.errors import StateConflict, ValidationError
from rhosocial.agentplane.security.delegated.base import (
    DECISION_APPROVE,
    DECISIONS,
    ERROR_MESSAGE_LIMIT,
    EVENT_CANCELLED,
    EVENT_COMPLETED,
    EVENT_CREATED,
    EVENT_DECIDED,
    EVENT_EXECUTED,
    EVENT_FAILED,
    EVENT_REVOKED,
    MODE_SESSION_WINDOW,
    RESULT_PAYLOAD,
    USE_EXHAUSTED,
    USE_EXPIRED,
    USE_FAILED,
    USE_NOT_FOUND,
    USE_OK,
    USE_REVOKED,
    USE_STARTED,
    USE_STATES,
    USE_SUBJECT_MISMATCH,
    USE_WRONG_MODE,
    DecisionOutcome,
    DelegatedLink,
    Delegation,
    DelegationEvent,
    DelegationReasons,
    ExecutionOutcome,
    LinkStatus,
    LinkUse,
    UsageEntry,
    UseClaim,
    params_digest,
    params_match,
    resolve_reasons,
)

from ..models.delegated_link import (
    STATE_APPROVED,
    STATE_CANCELLED,
    STATE_COMPLETED,
    STATE_DENIED,
    STATE_EXECUTED,
    STATE_EXPIRED,
    STATE_FAILED,
    STATE_PENDING,
    AsyncDelegatedLinkRecord,
)
from ..models.delegated_use import AsyncDelegatedLinkUseRecord
from ..models.delegation_event import AsyncDelegationEvent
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
        requester: str | None = None,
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
                requester=requester,
                payload=dict(fields),
                mode=entry.mode,
                max_uses=entry.max_uses,
                result_mode=entry.result_mode,
                max_executions=entry.max_executions,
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
        await self._event(token, EVENT_CREATED, actor=requester)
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

    async def decide(
        self,
        token: str,
        *,
        decision: str,
        subject: str | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> DecisionOutcome | None:
        """Record the one decision this link allows.

        Read first (purpose, binding, window), then one conditional update that
        repeats every condition. ``affected == 1`` is the win; a link settled by
        someone else between the two statements raises ``StateConflict`` rather
        than answering like an expired one.
        """
        if decision not in DECISIONS:
            raise ValidationError("decision must be approve or deny", details={"field": "decision"})
        now = _now()
        async with self.connection():
            record = await AsyncDelegatedLinkRecord.find_one(
                AsyncDelegatedLinkRecord.c.token == token
            )
            if record is None:
                return None
            if record.mode == MODE_SESSION_WINDOW:
                raise StateConflict(
                    "a session_window link is used with a subject session, not a decision"
                )
            if record.revoked_at is not None:
                return None
            entry = self._usages.get(str(record.purpose))
            if entry is None:
                return None
            if entry.subject_binding and (subject is None or subject != record.subject):
                return None
            effective = record.effective_state(now)
            if effective == STATE_EXPIRED:
                return None
            if effective != STATE_PENDING:
                raise StateConflict(
                    "this link was already decided",
                    details={"state": effective, "reason": "decided"},
                )
            covered = dict(params if params is not None else (record.payload or {}))
            grant = (
                now + timedelta(seconds=entry.grant_ttl_seconds)
                if decision == DECISION_APPROVE
                else None
            )
            query = AsyncDelegatedLinkRecord.query().where(
                (AsyncDelegatedLinkRecord.c.token == token)
                & (AsyncDelegatedLinkRecord.c.state == STATE_PENDING)
                & (AsyncDelegatedLinkRecord.c.expires_at > now)
                & AsyncDelegatedLinkRecord.c.revoked_at.is_null()
            )
            if entry.subject_binding:
                query = query.where(AsyncDelegatedLinkRecord.c.subject == subject)
            affected = await query.update_all(
                {
                    "state": STATE_APPROVED if decision == DECISION_APPROVE else STATE_DENIED,
                    "decision": decision,
                    "decided_at": now,
                    "decided_subject": subject,
                    "approved_params": covered if decision == DECISION_APPROVE else None,
                    "approved_params_digest": (
                        params_digest(covered) if decision == DECISION_APPROVE else None
                    ),
                    "grant_expires_at": grant,
                }
            )
            if affected != 1:
                raise StateConflict(
                    "this link changed while the decision was being recorded",
                    details={"reason": "raced"},
                )
        await self._event(token, EVENT_DECIDED, subject=subject, detail={"decision": decision})
        return DecisionOutcome(
            token=token,
            state=STATE_APPROVED if decision == DECISION_APPROVE else STATE_DENIED,
            decision=decision,
            decided_at=now,
            grant_expires_at=grant,
        )

    async def execute(
        self,
        token: str,
        *,
        subject: str | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> ExecutionOutcome | None:
        """Run an approved grant, at most as many times as it was granted.

        The execution count is read and then used as an update condition, so
        two racing executors cannot both increment it from the same value.
        """
        now = _now()
        async with self.connection():
            record = await AsyncDelegatedLinkRecord.find_one(
                AsyncDelegatedLinkRecord.c.token == token
            )
            if record is None:
                return None
            if record.mode == MODE_SESSION_WINDOW:
                raise StateConflict(
                    "a session_window link is used with a subject session, not an execution"
                )
            if record.revoked_at is not None:
                return None
            entry = self._usages.get(str(record.purpose))
            if entry is None:
                return None
            if entry.subject_binding and (subject is None or subject != record.subject):
                return None
            effective = record.effective_state(now)
            if effective == STATE_EXPIRED:
                return None
            if effective != STATE_APPROVED:
                raise StateConflict(
                    "this link is not approved for execution",
                    details={"state": effective},
                )
            if record.executions >= record.max_executions:
                raise StateConflict(
                    "this link has used every execution it was granted",
                    details={"state": effective, "executions": record.executions},
                )
            covered = dict(params if params is not None else (record.payload or {}))
            if not params_match(record.approved_params, covered):
                raise StateConflict(
                    "the parameters differ from what was approved",
                    details={"reason": "params_mismatch"},
                )
            query = AsyncDelegatedLinkRecord.query().where(
                (AsyncDelegatedLinkRecord.c.token == token)
                & (AsyncDelegatedLinkRecord.c.state == STATE_APPROVED)
                & (AsyncDelegatedLinkRecord.c.grant_expires_at > now)
                & (AsyncDelegatedLinkRecord.c.executions == record.executions)
            )
            affected = await query.update_all(
                {
                    "state": STATE_EXECUTED,
                    "executions": record.executions + 1,
                    "executed_at": now,
                }
            )
            if affected != 1:
                raise StateConflict(
                    "this link changed while the execution was starting",
                    details={"reason": "raced"},
                )
        await self._event(token, EVENT_EXECUTED, subject=subject)
        return ExecutionOutcome(
            token=token,
            state=STATE_EXECUTED,
            executions=record.executions + 1,
            started_at=now,
        )

    async def finish(
        self,
        token: str,
        *,
        ok: bool,
        result: Any = None,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> LinkStatus | None:
        """Close an execution as completed or failed.

        A payload result is stored only when the purpose declares that mode;
        the event row never carries it. The failure explanation is stored with
        the link so a later ``status`` poll answers without re-deriving it.
        """
        now = _now()
        async with self.connection():
            record = await AsyncDelegatedLinkRecord.find_one(
                AsyncDelegatedLinkRecord.c.token == token
            )
            if record is None:
                return None
            entry = self._usages.get(str(record.purpose))
            if record.state != STATE_EXECUTED:
                raise StateConflict(
                    "only an executed link can be finished",
                    details={"state": record.effective_state(now)},
                )
            message = error_message[:ERROR_MESSAGE_LIMIT] if error_message else None
            values: dict[str, Any] = {
                "state": STATE_COMPLETED if ok else STATE_FAILED,
                "finished_at": now,
                "error_code": error_code if not ok else None,
                "error_message": message if not ok else None,
            }
            if ok and record.result_mode == RESULT_PAYLOAD and entry is not None:
                values["result_payload"] = result
                values["result_expires_at"] = now + timedelta(seconds=entry.result_ttl_seconds)
            affected = await (
                AsyncDelegatedLinkRecord.query()
                .where(
                    (AsyncDelegatedLinkRecord.c.token == token)
                    & (AsyncDelegatedLinkRecord.c.state == STATE_EXECUTED)
                )
                .update_all(values)
            )
            if affected != 1:
                raise StateConflict(
                    "this link changed while the execution was finishing",
                    details={"reason": "raced"},
                )
        await self._event(
            token,
            EVENT_COMPLETED if ok else EVENT_FAILED,
            detail=({"error_code": error_code, "error_message": message} if error_code else None),
        )
        return await self.status(token, requester=record.requester)

    async def status(self, token: str, *, requester: str | None = None) -> LinkStatus | None:
        """The requester's view, bounded by the declared result mode."""
        async with self.connection():
            record = await AsyncDelegatedLinkRecord.find_one(
                AsyncDelegatedLinkRecord.c.token == token
            )
        if record is None:
            return None
        now = _now()
        is_requester = record.requester in (None, requester)
        available = False
        result = None
        if record.result_mode == RESULT_PAYLOAD and is_requester:
            expires = record.result_expires_at
            available = (
                record.result_payload is not None
                and record.result_viewed_at is None
                and (expires is None or now < expires)
            )
            if available:
                result = record.result_payload
        return LinkStatus(
            token=str(record.token),
            state=record.effective_state(now),
            purpose=str(record.purpose),
            subject=record.subject,
            requester=record.requester,
            decision=record.decision,
            error_code=record.error_code,
            error_message=record.error_message,
            link_expires_at=record.expires_at,
            grant_expires_at=record.grant_expires_at,
            executions=record.executions,
            max_executions=record.max_executions,
            result_mode=str(record.result_mode or "none"),
            result_available=available,
            result=result,
            fields=dict(record.payload or {}),
        )

    async def view_result(self, token: str, *, subject: str | None = None) -> Any:
        """Read a payload result once, then clear it."""
        now = _now()
        async with self.connection():
            record = await AsyncDelegatedLinkRecord.find_one(
                AsyncDelegatedLinkRecord.c.token == token
            )
            if record is None:
                return None
            entry = self._usages.get(str(record.purpose))
            if entry is not None and entry.subject_binding:
                if subject is None or subject != record.subject:
                    return None
            expires = record.result_expires_at
            if (
                record.result_mode != RESULT_PAYLOAD
                or record.result_payload is None
                or record.result_viewed_at is not None
                or (expires is not None and now >= expires)
            ):
                return None
            affected = await (
                AsyncDelegatedLinkRecord.query()
                .where(
                    (AsyncDelegatedLinkRecord.c.token == token)
                    & (AsyncDelegatedLinkRecord.c.result_viewed_at.is_null())
                )
                .update_all({"result_viewed_at": now})
            )
            return record.result_payload if affected == 1 else None

    async def cancel(
        self, token: str, *, subject: str | None = None, reason: str = ""
    ) -> LinkStatus | None:
        """Withdraw a link that has not executed yet."""
        now = _now()
        async with self.connection():
            record = await AsyncDelegatedLinkRecord.find_one(
                AsyncDelegatedLinkRecord.c.token == token
            )
            if record is None:
                return None
            effective = record.effective_state(now)
            if effective not in (STATE_PENDING, STATE_APPROVED):
                raise StateConflict(
                    "only a pending or approved link can be cancelled",
                    details={"state": effective},
                )
            affected = await (
                AsyncDelegatedLinkRecord.query()
                .where(
                    (AsyncDelegatedLinkRecord.c.token == token)
                    & (
                        (AsyncDelegatedLinkRecord.c.state == STATE_PENDING)
                        | (AsyncDelegatedLinkRecord.c.state == STATE_APPROVED)
                    )
                )
                .update_all({"state": STATE_CANCELLED, "cancelled_at": now})
            )
            if affected != 1:
                raise StateConflict(
                    "this link changed while it was being cancelled",
                    details={"reason": "raced"},
                )
        await self._event(
            token,
            EVENT_CANCELLED,
            subject=subject,
            detail={"reason": reason} if reason else None,
        )
        return await self.status(token, requester=record.requester)

    async def events(self, token: str) -> tuple[DelegationEvent, ...]:
        """The link's history, oldest first."""
        async with self.connection():
            rows = await (
                AsyncDelegationEvent.query()
                .where(AsyncDelegationEvent.c.token == token)
                .order_by(AsyncDelegationEvent.c.at)
                .all()
            )
        return tuple(
            DelegationEvent(
                token=str(row.token),
                event=str(row.event),
                at=row.at,
                actor=row.actor,
                subject=row.subject,
                detail=dict(row.detail) if isinstance(row.detail, dict) else None,
            )
            for row in rows
        )

    async def _event(
        self,
        token: str,
        event: str,
        *,
        actor: str | None = None,
        subject: str | None = None,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        """Append one audit row; separate from the transition's UPDATE."""
        async with self.connection():
            await AsyncDelegationEvent(
                token=token,
                event=event,
                at=_now(),
                actor=actor,
                subject=subject,
                detail=dict(detail) if detail else None,
            ).save()

    async def state(self, token: str) -> str | None:
        """The effective state, or ``None`` when the token is unknown."""
        async with self.connection():
            record = await AsyncDelegatedLinkRecord.find_one(
                AsyncDelegatedLinkRecord.c.token == token
            )
        if record is None:
            return None
        return record.effective_state(_now())

    # -- session_window uses --------------------------------------------------

    @staticmethod
    def _use_refusal(
        record: AsyncDelegatedLinkRecord | None, subject: str, now: datetime
    ) -> UseClaim | None:
        """Why this record cannot be used now, or ``None`` when it can."""
        if record is None:
            return UseClaim(False, USE_NOT_FOUND)
        if record.mode != MODE_SESSION_WINDOW:
            return UseClaim(False, USE_WRONG_MODE)
        if record.revoked_at is not None or record.state != STATE_PENDING:
            return UseClaim(False, USE_REVOKED)
        if record.expires_at is None or record.expires_at <= now:
            return UseClaim(False, USE_EXPIRED)
        if not subject or subject != record.subject:
            return UseClaim(False, USE_SUBJECT_MISMATCH)
        if record.max_uses is not None and int(record.uses or 0) >= record.max_uses:
            return UseClaim(False, USE_EXHAUSTED, remaining=0)
        return None

    async def claim_use(
        self,
        token: str,
        *,
        subject: str,
        action: str,
        params_digest: str,
    ) -> UseClaim:
        """Claim one use with a compare-and-swap on ``uses``.

        The read decides *whether* a claim is possible; the update decides who
        wins when two processes race. ``uses == used`` is the whole guard, so
        no application lock and no unit of work is needed.
        """
        now = _now()
        async with self.connection():
            for _ in range(3):
                record = await AsyncDelegatedLinkRecord.find_one(
                    AsyncDelegatedLinkRecord.c.token == token
                )
                refusal = self._use_refusal(record, subject, now)
                if refusal is not None:
                    return refusal
                assert record is not None
                used = int(record.uses or 0)
                affected = await (
                    AsyncDelegatedLinkRecord.query()
                    .where(
                        (AsyncDelegatedLinkRecord.c.token == token)
                        & (AsyncDelegatedLinkRecord.c.uses == used)
                        & (AsyncDelegatedLinkRecord.c.state == STATE_PENDING)
                        & AsyncDelegatedLinkRecord.c.revoked_at.is_null()
                    )
                    .update_all({"uses": used + 1})
                )
                if affected != 1:
                    continue
                use = AsyncDelegatedLinkUseRecord(
                    token=token,
                    subject=subject,
                    action=action,
                    params_digest=params_digest,
                    state=USE_STARTED,
                    created_at=now,
                )
                await use.save()
                remaining = None if record.max_uses is None else record.max_uses - (used + 1)
                return UseClaim(True, USE_OK, remaining=remaining, use_id=use.id)
        return UseClaim(False, USE_EXHAUSTED, remaining=0)

    async def record_use(
        self,
        token: str,
        use_id: int,
        *,
        state: str,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> None:
        """Finish a claimed use with its outcome."""
        if state not in USE_STATES or state == USE_STARTED:
            raise ValidationError(
                "use state must be completed or failed", details={"field": "state"}
            )
        message = None
        if error_message is not None:
            message = str(error_message)[:ERROR_MESSAGE_LIMIT]
        async with self.connection():
            await (
                AsyncDelegatedLinkUseRecord.query()
                .where(
                    (AsyncDelegatedLinkUseRecord.c.id == use_id)
                    & (AsyncDelegatedLinkUseRecord.c.token == token)
                )
                .update_all(
                    {
                        "state": state,
                        "error_code": error_code,
                        "error_message": message,
                        "finished_at": _now(),
                    }
                )
            )

    async def uses(self, token: str) -> tuple[LinkUse, ...]:
        """Every use recorded for a link, oldest first."""
        async with self.connection():
            rows = (
                await AsyncDelegatedLinkUseRecord.query()
                .where(AsyncDelegatedLinkUseRecord.c.token == token)
                .order_by((AsyncDelegatedLinkUseRecord.c.id, "ASC"))
                .all()
            )
        return tuple(
            LinkUse(
                token=str(row.token),
                use_id=int(row.id or 0),
                subject=str(row.subject),
                action=str(row.action),
                params_digest=str(row.params_digest),
                state=str(row.state),
                created_at=row.created_at or _now(),
                finished_at=row.finished_at,
                error_code=row.error_code,
                error_message=row.error_message,
            )
            for row in rows
        )

    async def revoke(self, token: str) -> bool:
        """Revoke a link; no further use or decision is accepted."""
        now = _now()
        async with self.connection():
            affected = await (
                AsyncDelegatedLinkRecord.query()
                .where(
                    (AsyncDelegatedLinkRecord.c.token == token)
                    & AsyncDelegatedLinkRecord.c.revoked_at.is_null()
                )
                .update_all({"revoked_at": now})
            )
        if affected == 1:
            await self._event(token, EVENT_REVOKED)
        return affected == 1

    async def fail_stale_uses(self, token: str, *, older_than_seconds: float = 3600) -> int:
        """Fail uses left ``started`` by a process that died mid-action.

        A use is claimed before the action runs, so a crash leaves a row that
        says nothing about the outcome. There is no background sweeper by
        design; an operator command calls this with the deployment's own
        staleness bound.
        """
        cutoff = _now() - timedelta(seconds=older_than_seconds)
        async with self.connection():
            return await (
                AsyncDelegatedLinkUseRecord.query()
                .where(
                    (AsyncDelegatedLinkUseRecord.c.token == token)
                    & (AsyncDelegatedLinkUseRecord.c.state == USE_STARTED)
                    & (AsyncDelegatedLinkUseRecord.c.created_at < cutoff)
                )
                .update_all(
                    {
                        "state": USE_FAILED,
                        "error_code": "stale",
                        "error_message": "the process ended before the use reported an outcome",
                        "finished_at": _now(),
                    }
                )
            )

    async def record_elicitation(self, token: str, *, session: str) -> None:
        """Note the one MCP conversation a URL elicitation was delivered on.

        The condition is "no conversation yet", so the first delivery wins: a
        link is issued once, and a later writer would claim an interaction it
        never had. An unknown token updates nothing.
        """
        if not session:
            return
        async with self.connection():
            await (
                AsyncDelegatedLinkRecord.query()
                .where(
                    (AsyncDelegatedLinkRecord.c.token == token)
                    & AsyncDelegatedLinkRecord.c.elicitation_session.is_null()
                )
                .update_all({"elicitation_session": session})
            )

    async def claim_elicitation_completion(self, token: str, *, session: str) -> bool:
        """Take the one completion notification this link owes ``session``.

        One conditional update is the whole claim: the row must still have no
        notification, and its recorded conversation must be this one.
        ``affected == 1`` is the only case that returns ``True``, so two waits
        racing on one link cannot both notify.
        """
        if not session:
            return False
        async with self.connection():
            affected = await (
                AsyncDelegatedLinkRecord.query()
                .where(
                    (AsyncDelegatedLinkRecord.c.token == token)
                    & (AsyncDelegatedLinkRecord.c.elicitation_session == session)
                    & AsyncDelegatedLinkRecord.c.elicitation_notified_at.is_null()
                )
                .update_all({"elicitation_notified_at": _now()})
            )
        return affected == 1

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
        if record.effective_state(now or _now()) != STATE_PENDING:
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
            uses=int(record.uses or 0),
            max_uses=record.max_uses,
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
        requester: str | None = None,
        reason_codes: Sequence[str] | None = None,
        **fields: Any,
    ) -> DelegatedLink:
        return await self._store().issue(
            purpose=purpose,
            ttl_seconds=ttl_seconds,
            subject=subject,
            requester=requester,
            reason_codes=reason_codes,
            **fields,
        )

    async def check(self, token: str, *, subject: str | None = None) -> Delegation | None:
        return await self._store().check(token, subject=subject)

    async def decide(
        self,
        token: str,
        *,
        decision: str,
        subject: str | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> DecisionOutcome | None:
        return await self._store().decide(token, decision=decision, subject=subject, params=params)

    async def execute(
        self,
        token: str,
        *,
        subject: str | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> ExecutionOutcome | None:
        return await self._store().execute(token, subject=subject, params=params)

    async def finish(
        self,
        token: str,
        *,
        ok: bool,
        result: Any = None,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> LinkStatus | None:
        return await self._store().finish(
            token,
            ok=ok,
            result=result,
            error_code=error_code,
            error_message=error_message,
        )

    async def status(self, token: str, *, requester: str | None = None) -> LinkStatus | None:
        return await self._store().status(token, requester=requester)

    async def view_result(self, token: str, *, subject: str | None = None) -> Any:
        return await self._store().view_result(token, subject=subject)

    async def cancel(
        self, token: str, *, subject: str | None = None, reason: str = ""
    ) -> LinkStatus | None:
        return await self._store().cancel(token, subject=subject, reason=reason)

    async def events(self, token: str) -> tuple[DelegationEvent, ...]:
        return await self._store().events(token)

    async def state(self, token: str) -> str | None:
        return await self._store().state(token)

    async def claim_use(
        self,
        token: str,
        *,
        subject: str,
        action: str,
        params_digest: str,
    ) -> UseClaim:
        return await self._store().claim_use(
            token, subject=subject, action=action, params_digest=params_digest
        )

    async def record_use(
        self,
        token: str,
        use_id: int,
        *,
        state: str,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> None:
        return await self._store().record_use(
            token,
            use_id,
            state=state,
            error_code=error_code,
            error_message=error_message,
        )

    async def uses(self, token: str) -> tuple[LinkUse, ...]:
        return await self._store().uses(token)

    async def revoke(self, token: str) -> bool:
        return await self._store().revoke(token)

    async def fail_stale_uses(self, token: str, *, older_than_seconds: float = 3600) -> int:
        return await self._store().fail_stale_uses(token, older_than_seconds=older_than_seconds)

    async def record_elicitation(self, token: str, *, session: str) -> None:
        return await self._store().record_elicitation(token, session=session)

    async def claim_elicitation_completion(self, token: str, *, session: str) -> bool:
        return await self._store().claim_elicitation_completion(token, session=session)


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
