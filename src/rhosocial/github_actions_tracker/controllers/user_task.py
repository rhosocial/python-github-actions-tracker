# src/rhosocial/github_actions_tracker/controllers/user_task.py
"""The user task store: create, read, complete and wait, all with the ORM.

A task bridges two processes -- the MCP listener creates it, the Web listener
redeems it -- so the record lives in ``ghat_user_tasks`` and both sides read
the same row.

Two properties are worth naming:

* **One waiting task per target.** ``active_key`` duplicates ``target_key``
  while pending and is NULL once terminal, and the table's
  ``UNIQUE(subject, active_key)`` makes that the database's rule. A racing
  create loses on the constraint and then returns the winner's task, so the
  caller never sees an error for asking twice.
* **Completion is one conditional update.** It repeats every condition it read
  (pending, unexpired, same subject) and reports the affected rows, so two
  racing completions cannot both win. No lock and no unit of work.

The store grants nothing: the page runs the action in the person's own session,
and this class only records the task and its outcome.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import monotonic
from typing import Any

from rhosocial.activerecord.backend.errors import IntegrityError

from ..models.task_event import (
    EVENT_COMPLETED,
    EVENT_CREATED,
    EVENT_DECLINED,
    AsyncTaskEvent,
)
from ..models.user_task import (
    SOURCE_EXECUTED,
    SOURCE_OBSERVED,
    STATE_COMPLETED,
    STATE_DECLINED,
    STATE_EXPIRED,
    STATE_PENDING,
    AsyncUserTask,
)
from .mixins import DatabaseConnectionMixin

#: How long an inbox keeps a finished-by-expiry task visible, in hours. The
#: point is to answer "I opened it too late", not to keep a history.
DEFAULT_EXPIRED_VISIBLE_HOURS = 24
#: Poll interval of ``wait``, in seconds.
DEFAULT_POLL_SECONDS = 1.0


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class TaskView:
    """The public projection of one task row.

    It carries no secret: ``target`` is what the page shows read-only,
    ``intent`` is the agent's statement, and ``outcome`` is a small dict the
    action's own vocabulary filled in.
    """

    uuid: str
    url: str
    action_id: str
    target: dict[str, Any]
    target_key: str
    intent: str
    subject: str
    state: str
    source: str | None
    outcome: dict[str, Any] | None
    created_at: datetime | None
    expires_at: datetime | None


@dataclass(frozen=True)
class TaskIssue:
    """What ``create`` returns: the task, and whether it was already waiting."""

    task: TaskView
    reused: bool


@dataclass(frozen=True)
class TaskWait:
    """What ``wait`` returns: a terminal state, or a timeout on a live task."""

    state: str
    timed_out: bool


class AsyncUserTaskStore(DatabaseConnectionMixin):
    """User tasks persisted in the tracker's own database."""

    def __init__(
        self,
        *,
        database: Any = None,
        base_url: str = "",
        endpoint: str = "/admin/tasks",
        ttl_seconds: int = 900,
        expired_visible_hours: int = DEFAULT_EXPIRED_VISIBLE_HOURS,
        **kwargs: Any,
    ) -> None:
        super().__init__(database=database, **kwargs)
        self._base_url = base_url.rstrip("/")
        self._endpoint = endpoint.rstrip("/")
        self._ttl_seconds = int(ttl_seconds)
        self._expired_visible = timedelta(hours=int(expired_visible_hours))

    def bind(self, database: Any) -> None:
        """Attach the process pool, for a store built before the container."""
        self._database = database

    # -- target normalisation --------------------------------------------------

    @staticmethod
    def normalize_target(action_id: str, target: Any) -> str:
        """The de-duplication key of one action's target.

        Repository actions share one key (``owner/name`` lower-cased) so
        register and unregister of the same repository cannot both be waiting.
        Credential actions key on the alias.
        """
        fields = dict(target or {})
        if action_id in ("repo_register", "repo_unregister"):
            return str(fields.get("repository") or "").strip().lower()
        return str(fields.get("credential_name") or "").strip()

    # -- projection ------------------------------------------------------------

    def _view(self, record: AsyncUserTask, now: datetime) -> TaskView:
        return TaskView(
            uuid=str(record.token),
            url=f"{self._base_url}{self._endpoint}/{record.token}",
            action_id=str(record.action_id),
            target=dict(record.target or {}),
            target_key=str(record.target_key or ""),
            intent=str(record.intent or ""),
            subject=str(record.subject or ""),
            state=record.effective_state(now),
            source=record.source,
            outcome=dict(record.outcome) if isinstance(record.outcome, dict) else None,
            created_at=record.created_at,
            expires_at=record.expires_at,
        )

    async def _event(
        self,
        token: str,
        event: str,
        *,
        subject: str | None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        async with self.connection():
            await AsyncTaskEvent(
                token=token,
                event=event,
                at=_now(),
                subject=subject,
                detail=detail,
            ).save()

    # -- create / read ---------------------------------------------------------

    async def create(
        self,
        *,
        action_id: str,
        target: Any,
        intent: str,
        subject: str,
        ttl_seconds: int | None = None,
    ) -> TaskIssue:
        """Create the task, or return the one already waiting for this target."""
        now = _now()
        target_fields = dict(target or {})
        target_key = self.normalize_target(action_id, target_fields)
        expires = now + timedelta(seconds=int(ttl_seconds or self._ttl_seconds))
        async with self.connection():
            existing = await AsyncUserTask.find_one(
                (AsyncUserTask.c.subject == subject) & (AsyncUserTask.c.active_key == target_key)
            )
            if existing is not None and existing.effective_state(now) == STATE_PENDING:
                return TaskIssue(self._view(existing, now), reused=True)
            token = uuid.uuid4().hex
            record = AsyncUserTask(
                token=token,
                subject=subject,
                action_id=action_id,
                target=target_fields,
                target_key=target_key,
                active_key=target_key,
                intent=intent,
                state=STATE_PENDING,
                created_at=now,
                expires_at=expires,
            )
            try:
                await record.save()
            except IntegrityError:
                # A concurrent request won the unique constraint; return its row.
                winner = await AsyncUserTask.find_one(
                    (AsyncUserTask.c.subject == subject)
                    & (AsyncUserTask.c.active_key == target_key)
                )
                if winner is None:
                    raise
                return TaskIssue(self._view(winner, now), reused=True)
        await self._event(
            token,
            EVENT_CREATED,
            subject=subject,
            detail={"action_id": action_id, "target_key": target_key},
        )
        return TaskIssue(self._view(record, now), reused=False)

    async def load(self, token: str, *, subject: str | None = None) -> TaskView | None:
        """The task, if it exists and belongs to ``subject``."""
        now = _now()
        async with self.connection():
            record = await AsyncUserTask.find_one(AsyncUserTask.c.token == token)
        if record is None:
            return None
        if subject is not None and str(record.subject or "") != subject:
            return None
        return self._view(record, now)

    async def list_for(self, subject: str, *, include_expired: bool = True) -> tuple[TaskView, ...]:
        """The subject's inbox: waiting tasks, plus recently expired ones."""
        now = _now()
        async with self.connection():
            rows = (
                await AsyncUserTask.query()
                .where(AsyncUserTask.c.subject == subject)
                .order_by((AsyncUserTask.c.created_at, "DESC"))
                .all()
            )
        views: list[TaskView] = []
        for record in rows:
            view = self._view(record, now)
            if view.state == STATE_PENDING:
                views.append(view)
            elif view.state == STATE_EXPIRED and include_expired:
                if (
                    record.expires_at is not None
                    and record.expires_at >= now - self._expired_visible
                ):
                    views.append(view)
        return tuple(views)

    # -- terminal states -------------------------------------------------------

    async def complete(
        self,
        token: str,
        *,
        subject: str,
        outcome: dict[str, Any],
        source: str = SOURCE_EXECUTED,
    ) -> bool:
        """Record that the action ran. False means the task was no longer live."""
        now = _now()
        async with self.connection():
            affected = (
                await AsyncUserTask.query()
                .where(
                    (AsyncUserTask.c.token == token)
                    & (AsyncUserTask.c.subject == subject)
                    & (AsyncUserTask.c.state == STATE_PENDING)
                    & (AsyncUserTask.c.expires_at > now)
                )
                .update_all(
                    {
                        "state": STATE_COMPLETED,
                        "source": source,
                        "outcome": dict(outcome),
                        "active_key": None,
                        "completed_at": now,
                        "completed_by": subject,
                    }
                )
            )
        if affected != 1:
            return False
        await self._event(
            token,
            EVENT_COMPLETED,
            subject=subject,
            detail={"source": source, "status": str(outcome.get("status", ""))},
        )
        return True

    async def decline(self, token: str, *, subject: str) -> bool:
        """Record the person's refusal. Idempotent: False if no longer live."""
        now = _now()
        async with self.connection():
            affected = (
                await AsyncUserTask.query()
                .where(
                    (AsyncUserTask.c.token == token)
                    & (AsyncUserTask.c.subject == subject)
                    & (AsyncUserTask.c.state == STATE_PENDING)
                    & (AsyncUserTask.c.expires_at > now)
                )
                .update_all(
                    {
                        "state": STATE_DECLINED,
                        "active_key": None,
                        "declined_at": now,
                        "declined_by": subject,
                    }
                )
            )
        if affected != 1:
            return False
        await self._event(token, EVENT_DECLINED, subject=subject)
        return True

    # -- waiting ---------------------------------------------------------------

    async def wait(
        self,
        token: str,
        *,
        subject: str,
        timeout_seconds: float,
        observe: Callable[[], Awaitable[bool]] | None = None,
        poll_seconds: float = DEFAULT_POLL_SECONDS,
    ) -> TaskWait:
        """Wait for the task to end, or for ``timeout_seconds`` to pass.

        ``observe`` is the action's own postcondition check. When it reports
        true the task is completed as ``observed``: someone did the work by
        another route (CLI, the manage page) and the row must not keep the
        caller waiting for a page nobody will submit.
        """
        deadline = monotonic() + max(0.0, float(timeout_seconds))
        while True:
            view = await self.load(token, subject=subject)
            if view is None:
                return TaskWait(state="invalid", timed_out=False)
            if view.state in (STATE_COMPLETED, STATE_DECLINED, STATE_EXPIRED):
                return TaskWait(state=view.state, timed_out=False)
            if observe is not None and await observe():
                await self.complete(
                    token,
                    subject=subject,
                    outcome={"status": "succeeded"},
                    source=SOURCE_OBSERVED,
                )
                continue
            remaining = deadline - monotonic()
            if remaining <= 0:
                return TaskWait(state=view.state, timed_out=True)
            await asyncio.sleep(min(poll_seconds, remaining))


__all__ = [
    "AsyncUserTaskStore",
    "DEFAULT_EXPIRED_VISIBLE_HOURS",
    "DEFAULT_POLL_SECONDS",
    "TaskIssue",
    "TaskView",
    "TaskWait",
]
