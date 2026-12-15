# src/rhosocial/github_actions_tracker/controllers/maintenance.py
"""Operator maintenance flows, kept out of the CLI adapter.

The CLI parses arguments and prints; deciding which rows a purge touches, how a
backfill walks the tables and what an export contains is a flow, and flows live
in controllers. The adapter therefore imports this module only -- never a
model -- and receives plain reports to print.

Every operation borrows one connection per database block from the injected
source, like the other controllers.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from ..models import (
    ASYNC_MODELS,
    AsyncJob,
    AsyncJobLog,
    AsyncRunAttempt,
    AsyncStep,
    AsyncStepLog,
    AsyncWebhookDelivery,
    AsyncWorkflowRun,
)
from .mixins import DatabaseConnectionMixin

logger = logging.getLogger(__name__)

#: Rows one backfill pass reads at a time. The walk pages by id, so a table of
#: any size is covered with a bounded amount of memory.
_BACKFILL_BATCH = 500


@dataclass(frozen=True)
class CleanupReport:
    """What a purge deleted, by table."""

    runs: int = 0
    step_logs: int = 0
    job_logs: int = 0
    deliveries: int = 0


@dataclass(frozen=True)
class BackfillReport:
    """How many log rows a backfill filled (or would fill), by table."""

    job_logs: int = 0
    step_logs: int = 0


@dataclass(frozen=True)
class TableCount:
    """One table and its row count."""

    table: str
    rows: int | None


@dataclass(frozen=True)
class DeliverySummary:
    """One webhook delivery as the ledger view shows it."""

    received_at: datetime | None
    event_type: str
    repository_full_name: str | None
    github_run_id: int | None
    github_job_id: int | None
    handled: bool
    reason: str | None
    delivery_id: str | None


class MaintenanceController(DatabaseConnectionMixin):
    """The flows behind the database management CLI."""

    # -- retention ------------------------------------------------------------

    async def cleanup(
        self,
        *,
        runs_before_days: int | None = None,
        logs_before_days: int | None = None,
        deliveries_before_days: int | None = None,
    ) -> CleanupReport:
        """Delete rows older than each window; a ``None`` window is untouched."""
        now = datetime.now(timezone.utc)
        runs = step_logs = job_logs = deliveries = 0
        async with self.connection():
            if runs_before_days is not None:
                cutoff = now - timedelta(days=runs_before_days)
                runs = (
                    await AsyncWorkflowRun.query()
                    .where(AsyncWorkflowRun.c.created_at < cutoff)
                    .delete_all()
                )
            if logs_before_days is not None:
                cutoff = now - timedelta(days=logs_before_days)
                # Both log tables: step logs are the preferred copy and job logs
                # the fallback, and a purge that forgot one would leave rows
                # nobody can reach through the read path.
                step_logs = (
                    await AsyncStepLog.query()
                    .where(AsyncStepLog.c.created_at < cutoff)
                    .delete_all()
                )
                job_logs = (
                    await AsyncJobLog.query().where(AsyncJobLog.c.created_at < cutoff).delete_all()
                )
            if deliveries_before_days is not None:
                cutoff = now - timedelta(days=deliveries_before_days)
                # Only the ledger rows go: the deliveries themselves are already
                # applied to the run/job rows, and GitHub keeps its own copy for
                # 30 days if one needs to be inspected again.
                deliveries = (
                    await AsyncWebhookDelivery.query()
                    .where(AsyncWebhookDelivery.c.received_at < cutoff)
                    .delete_all()
                )
        return CleanupReport(
            runs=runs, step_logs=step_logs, job_logs=job_logs, deliveries=deliveries
        )

    # -- backfill -------------------------------------------------------------

    async def backfill_log_times(self, *, dry_run: bool = False) -> BackfillReport:
        """Copy each log row's attempt trigger time into ``attempt_created_at``.

        Idempotent: running it twice recomputes the same values. A row whose
        attempt has no GitHub creation time stays ``NULL`` rather than
        inventing one.
        """
        async with self.connection():
            job_logs = await self._backfill_log(AsyncJobLog, dry_run=dry_run)
            step_logs = await self._backfill_log(AsyncStepLog, dry_run=dry_run)
        return BackfillReport(job_logs=job_logs, step_logs=step_logs)

    async def _backfill_log(self, model: Any, *, dry_run: bool) -> int:
        filled = 0
        last_id = 0
        while True:
            rows = (
                await model.query()
                .where(model.c.attempt_created_at.is_null() & (model.c.id > last_id))
                .order_by((model.c.id, "ASC"))
                .limit(_BACKFILL_BATCH)
                .all()
            )
            if not rows:
                return filled
            for row in rows:
                last_id = max(last_id, int(row.id or 0))
                attempt = await self._attempt_of(row)
                if attempt is None or attempt.github_created_at is None:
                    continue
                filled += 1
                if not dry_run:
                    # One row, one write: a plain UPDATE by id, not a save()
                    # that would have to reason about the composite key.
                    await model.query().where(model.c.id == row.id).update_all(
                        {"attempt_created_at": attempt.github_created_at}
                    )
            if dry_run and len(rows) < _BACKFILL_BATCH:
                return filled

    async def _attempt_of(self, log: Any) -> Any:
        """The run attempt a job log or step log belongs to, if it still exists."""
        if isinstance(log, AsyncJobLog):
            job = await AsyncJob.find_one(AsyncJob.c.id == log.job_id)
        else:
            step = await AsyncStep.find_one(AsyncStep.c.id == log.step_id)
            job = None if step is None else await AsyncJob.find_one(AsyncJob.c.id == step.job_id)
        if job is None:
            return None
        return await AsyncRunAttempt.find_one(AsyncRunAttempt.c.id == job.attempt_id)

    # -- inspection -----------------------------------------------------------

    async def table_counts(self, tables: tuple[str, ...]) -> list[TableCount]:
        """Count every named table, through the model that maps it."""
        by_table = self._models_by_table()
        counts: list[TableCount] = []
        async with self.connection():
            for table in tables:
                model = by_table.get(table)
                if model is None:
                    counts.append(TableCount(table=table, rows=None))
                    continue
                counts.append(TableCount(table=table, rows=await model.query().count()))
        return counts

    async def recent_deliveries(
        self,
        *,
        unhandled: bool = False,
        stream: str | None = None,
        limit: int = 20,
    ) -> list[DeliverySummary]:
        """The newest deliveries, optionally only unhandled ones of one stream."""
        limit = max(1, limit)
        async with self.connection():
            query = AsyncWebhookDelivery.query()
            if unhandled:
                query = query.where(AsyncWebhookDelivery.c.handled == False)  # noqa: E712
            if stream:
                query = query.where(AsyncWebhookDelivery.c.event_type == stream)
            rows = (
                await query.order_by((AsyncWebhookDelivery.c.received_at, "DESC"))
                .limit(limit)
                .all()
            )
        return [
            DeliverySummary(
                received_at=row.received_at,
                event_type=row.event_type,
                repository_full_name=row.repository_full_name,
                github_run_id=row.github_run_id,
                github_job_id=row.github_job_id,
                handled=row.handled,
                reason=row.reason,
                delivery_id=row.delivery_id,
            )
            for row in rows
        ]

    async def export_table(self, table: str) -> list[dict[str, Any]] | None:
        """Every row of one table as a dict, or ``None`` for an unknown table.

        The model is the projection of the table this project knows: a column
        no model maps is not exported.
        """
        model = self._models_by_table().get(table)
        if model is None:
            return None
        async with self.connection():
            rows = await model.query().all()
        return [row.model_dump() for row in rows]

    def _models_by_table(self) -> dict[str, Any]:
        """The async twin per table, the one a running process binds."""
        return {model.table_name(): model for model in ASYNC_MODELS}


__all__ = [
    "BackfillReport",
    "CleanupReport",
    "DeliverySummary",
    "MaintenanceController",
    "TableCount",
]
