# src/rhosocial/github_actions_tracker/adapters/cli/db.py
"""Database management CLI (rhosocial-github-actions-tracker-db)."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Coroutine
from datetime import date, datetime, timedelta, timezone
from typing import Any

from rhosocial.activerecord.backend.impl.postgres.async_support import run_coroutine
from rhosocial.activerecord.backend.impl.postgres.backend import AsyncPostgresBackend
from rhosocial.activerecord.backend.impl.postgres.config import PostgresConnectionConfig

from ...models.impl.postgres import TABLES, missing_tables, schema_identifier
from ...models.impl.postgres.migration import Provisioning
from ...models.impl.postgres.partitions import shift_months


def get_connection_config() -> PostgresConnectionConfig:
    """The connection coordinates, from the same settings the service reads.

    A maintenance tool that parsed ``GHAT_DB_*`` itself could drift from
    the service it is preparing a database for; there is one vocabulary of
    variables, and :class:`~rhosocial.github_actions_tracker.config.Settings` holds
    it.
    """
    from ...config import get_settings
    from ...database import Database

    return Database.connection_config(get_settings())


def _run(coro: Coroutine[Any, Any, None]) -> None:
    """Run a coroutine on a loop psycopg accepts on Windows."""
    run_coroutine(coro)


async def cmd_ensure_database(args: argparse.Namespace) -> None:
    """Create the database itself when the server does not have it.

    Database lifecycle, not schema: this is the ``CREATE DATABASE`` a first
    deployment needs before any statement can be applied, and it is why the
    container's init script runs it before the named queries. Typed statements
    from the backend's own DDL, like the schema, and no table is touched.
    """
    from ...database import PostgresServer

    config = get_connection_config()
    created = await PostgresServer(config, args.maintenance_db).ensure()
    if created:
        print(f"Database '{config.database}' did not exist; created it.")
    else:
        print(f"Database '{config.database}' already exists.")


async def cmd_init(args: argparse.Namespace) -> None:
    """Apply the schema's named queries: database, schema, tables, indexes, partitions.

    By default the database itself is created first when the server does not have
    it: this project keeps no migrations, so a first deployment -- the container's
    init.d schema script included -- must be able to converge against a database
    name that does not exist yet. ``--no-create-database`` assumes it does.

    The tables are not created here by this package: they are the named queries in
    :mod:`...models.impl.postgres.schema`, applied in the order
    :class:`...models.impl.postgres.migration.Provisioning` decides. That is the
    same list a deploy gets from ``db schema --commands`` and runs through the
    backend CLI, so there is one definition rather than one per entry point.
    """
    if not args.no_create_database:
        await cmd_ensure_database(args)
    backend = AsyncPostgresBackend(connection_config=get_connection_config())
    try:
        await backend.connect()
        # Every statement is rendered by the dialect, and a partition or identity
        # clause is gated on the server version -- which the dialect only learns
        # in introspect_and_adapt(). The test fixture does this too; a bare
        # connect() leaves the version unknown and the DDL fails with
        # UnsupportedFeatureError.
        await backend.introspect_and_adapt()
        from ...config import get_settings

        schema = schema_identifier(get_settings().database.schema_name) or ""
        await Provisioning(backend.dialect, schema).create_all(backend)
        print("Database initialized successfully.")
    finally:
        await backend.disconnect()


async def cmd_reset(args: argparse.Namespace) -> None:
    """Drop and recreate every table, through the same named queries.

    This project keeps no migrations: the named queries are the single source of
    truth, so a schema change is applied by rebuilding the database rather than by
    altering it in place.
    """
    backend = AsyncPostgresBackend(connection_config=get_connection_config())
    try:
        await backend.connect()
        # The drop and the recreate are rendered by the dialect, so the server
        # version has to be known first.
        await backend.introspect_and_adapt()
        if not args.yes:
            print("This drops every ghat_* table and all stored CI history.")
            print("Re-run with --yes to confirm.")
            return
        from ...config import get_settings

        schema = schema_identifier(get_settings().database.schema_name) or ""
        await Provisioning(backend.dialect, schema).reset(backend)
        print("Database reset: all tables dropped and recreated.")
    finally:
        await backend.disconnect()


def cmd_schema(args: argparse.Namespace) -> None:
    """Print what a deploy applies, without applying it.

    Two shapes, because they answer different questions: ``--commands`` is the
    backend-CLI invocation per named query (what CI and the container's init
    script run), and the default is the rendered SQL (what a reviewer reads). No
    connection is opened, so this is safe to run anywhere -- and it never issues
    DDL, which is the whole reason provisioning is deploy work.
    """
    from rhosocial.activerecord.backend.impl.postgres.dialect import PostgresDialect

    from ...config import get_settings
    from ...models.impl.postgres import schema as postgres_schema

    dialect = PostgresDialect(postgres_schema.POSTGRES_VERSION)
    schema = schema_identifier(get_settings().database.schema_name) or ""
    plan = Provisioning(dialect, schema)
    if args.statements:
        for sql, _params in plan.statements():
            print(f"{sql};")
        return
    for command in plan.commands():
        print(command)


async def cmd_is_initialized(args: argparse.Namespace) -> None:
    """Exit 0 when the schema is present, 1 when this is a first boot.

    The container's init.d runner calls this before running any operational
    script. It has to answer without creating anything, so database existence is
    checked through the maintenance connection (connecting to an absent database
    fails at the driver) and then the tables are counted in the target database.
    """
    config = get_connection_config()

    from ...database import PostgresServer

    if not await PostgresServer(config, args.maintenance_db).exists():
        print(f"Database '{config.database}' does not exist; not initialized.")
        raise SystemExit(1)

    backend = AsyncPostgresBackend(connection_config=config)
    try:
        await backend.connect()
        # The introspection answers are gated on the server version, exactly as
        # the DDL paths above prepare for.
        await backend.introspect_and_adapt()
        from ...config import get_settings

        schema = schema_identifier(get_settings().database.schema_name) or ""
        missing = await missing_tables(backend, schema=schema)
        if missing:
            print(
                f"Database '{config.database}' is missing {len(missing)} table(s); "
                "not initialized."
            )
            raise SystemExit(1)
        print(f"Database '{config.database}' is initialized.")
    finally:
        await backend.disconnect()


async def cmd_drop(args: argparse.Namespace) -> None:
    """Drop the configured database after disconnecting its sessions.

    ``reset`` rebuilds the schema in place; this removes the database itself,
    which is what a teardown needs. The maintenance connection is separate, as
    PostgreSQL refuses to drop the database it is connected to.
    """
    config = get_connection_config()
    if not args.yes:
        print(f"This drops the database '{config.database}' and all stored CI history.")
        print("Re-run with --yes to confirm.")
        return

    from ...database import PostgresServer

    dropped = await PostgresServer(config, args.maintenance_db).drop()
    if dropped:
        print(f"Database '{config.database}' dropped.")
    else:
        print(f"Database '{config.database}' did not exist; nothing to drop.")


async def cmd_cleanup(args: argparse.Namespace) -> None:
    """Cleanup old data, through the models that own the rows."""
    from ...controllers import MaintenanceController
    from ...database import Database

    if args.logs_before:
        # Deprecated, and said so before the work starts: with the log tables
        # partitioned, a row-by-row delete is the expensive shape of the same
        # intent, and it leaves the space for a vacuum to reclaim later.
        print(
            "Note: --logs-before deletes rows; the log tables are now "
            "partitioned by month, so `partitions --drop-before "
            "<N>m` drops the same months in one metadata operation and "
            "needs no vacuum. Prefer it; this flag remains for pre-partition "
            "data."
        )

    database = await Database.create()
    try:
        report = await MaintenanceController(database=database).cleanup(
            runs_before_days=_days(args.runs_before),
            logs_before_days=_days(args.logs_before),
            deliveries_before_days=_days(args.deliveries_before),
        )
    finally:
        await database.close()

    if args.runs_before:
        print(f"Deleted {report.runs} old runs.")
    if args.logs_before:
        print(f"Deleted {report.step_logs} old rows from ghat_step_logs.")
        print(f"Deleted {report.job_logs} old rows from ghat_job_logs.")
    if args.deliveries_before:
        print(f"Deleted {report.deliveries} old webhook deliveries.")


def _days(window: str | None) -> int | None:
    """``"90d"`` as 90; ``None`` stays ``None`` (the flag was not given)."""
    if not window:
        return None
    return int(window.rstrip("d"))


async def cmd_partitions(args: argparse.Namespace) -> None:
    """List, create and drop the log tables' monthly partitions.

    The log tables are partitioned by the month their job finished, so a month is
    one unit: the write path needs it to exist, and cleanup drops it whole. This
    command is the operator's view of those two facts, and it never touches the
    parent tables.

    Every maintenance action is **dry by default** -- listing is not, and
    ``--ensure`` is idempotent so it needs no guard -- because dropping a month is
    irreversible and ``--drop-before`` is the one action here that deletes data.
    """
    from ...models.impl.postgres import partitions

    backend = AsyncPostgresBackend(connection_config=get_connection_config())
    created: tuple[str, ...] = ()
    listed: list[Any] = []
    dropped: list[str] = []
    try:
        await backend.connect()
        # Partition tree queries and DDL are gated on the server version.
        await backend.introspect_and_adapt()

        if getattr(args, "ensure", None) is not None:
            created = await partitions.ensure_through(backend, args.ensure)

        if getattr(args, "drop_before", None):
            cutoff = _months_before_parse(args.drop_before)
            dropped = await partitions.drop_before(backend, cutoff, dry_run=not args.drop_old)

        if getattr(args, "list", False) or not (
            getattr(args, "ensure", None) is not None or getattr(args, "drop_before", None)
        ):
            # A bare ``partitions`` command answers with the list, which is the
            # question it exists for; an action that names itself answers with
            # what it did, and an empty result is a line about nothing to do
            # rather than a page of unchanged partitions.
            report = await partitions.list_partitions(backend)
            listed = list(report.partitions)
            differences = list(report.differences)
        else:
            differences = []
    finally:
        await backend.disconnect()

    if getattr(args, "json", False):
        print(
            json.dumps(
                {
                    "created": list(created),
                    "dropped": dropped,
                    "differences": [
                        {"table": table, "bucket": bucket.isoformat()}
                        for table, bucket in differences
                    ],
                    "partitions": [
                        {
                            "table": info.table,
                            "partition": info.partition,
                            "bucket": info.bucket.isoformat() if info.bucket else None,
                            "rows": info.rows,
                            "bytes": info.bytes,
                        }
                        for info in listed
                    ],
                },
                indent=2,
            )
        )
        return

    if created:
        print(f"Ensured {len(created)} partition(s) exist.")
    if getattr(args, "drop_before", None) and not dropped:
        print(
            f"No partition is wholly before {_months_before_parse(args.drop_before).isoformat()}; "
            "nothing to drop."
        )
    if dropped:
        verb = "Would drop" if not args.drop_old else "Dropped"
        print(f"{verb} {len(dropped)} partition(s):")
        for name in dropped:
            print(f"  {name}")
        if not args.drop_old:
            print("Nothing was dropped; re-run with --drop-old to do it.")
    if listed:
        print("Partitions:")
        print("-" * 68)
        current_table = None
        for info in listed:
            if info.table != current_table:
                current_table = info.table
                print(f"  {info.table}")
            size = _bytes(info.bytes)
            rows = "?" if info.rows is None else str(info.rows)
            bucket = info.bucket.isoformat() if info.bucket else "?"
            print(f"    {info.partition:<26} bucket={bucket} {size:>10} {rows:>9} rows")
    elif getattr(args, "list", False):
        # An empty answer is the important one: a partitioned table with no
        # partitions refuses every write, so "none" is a state an operator must
        # see rather than an empty line.
        print(
            "No partitions exist; a write into a new month will fail until "
            "some are created (--ensure N)."
        )
    if differences:
        print("Asymmetries (a month one table has and the other lacks):")
        for table, bucket in differences:
            print(f"  {table} has {bucket.isoformat()}, the other table does not")


def _months_before_parse(value: str) -> date:
    """``6m`` means "six months before this one", as a month start.

    A plain number of days is also accepted, because ``db cleanup`` spells its
    windows that way and an operator should not have to translate. Both spellings
    are ranges over months, which is what a partition is.
    """
    text = (value or "").strip().lower()
    this_month = datetime.now(timezone.utc).date().replace(day=1)
    if text.endswith("m"):
        return shift_months(this_month, -int(text[:-1] or "1"))
    if text.endswith("d"):
        days = int(text[:-1])
        return (datetime.now(timezone.utc).date() - timedelta(days=days)).replace(day=1)
    return shift_months(this_month, -int(text or "1"))


async def cmd_backfill_log_times(args: argparse.Namespace) -> None:
    """Give log rows written before the column existed their execution's time.

    Renamed in behaviour, not only in name: the address of a log row is the
    **trigger time of the execution it belongs to**
    (``ghat_run_attempts.github_created_at``), not a month derived from when the
    job happened to finish. That value is a copy of a column that never changes,
    so this backfill copies it -- nothing is guessed, and a row whose attempt
    has no GitHub creation time stays ``NULL`` rather than inventing one.

    Idempotent by construction: running it twice recomputes the same values, so
    it is safe to interrupt. ``--dry-run`` reports what it would touch without
    touching it.
    """
    from ...controllers import MaintenanceController
    from ...database import Database

    dry_run = bool(args.dry_run)
    if dry_run:
        print("Dry run: the rows each pass would change.")
    database = await Database.create()
    try:
        report = await MaintenanceController(database=database).backfill_log_times(dry_run=dry_run)
    finally:
        await database.close()
    verb = "would fill" if dry_run else "filled"
    print(f"  ghat_job_logs: {report.job_logs} rows {verb}")
    print(f"  ghat_step_logs: {report.step_logs} rows {verb}")
    if not dry_run:
        print("attempt_created_at backfilled.")


async def cmd_stats(args: argparse.Namespace) -> None:
    """Show database statistics, counted through the models."""
    from ...controllers import MaintenanceController
    from ...database import Database

    database = await Database.create()
    try:
        counts = await MaintenanceController(database=database).table_counts(TABLES)
    finally:
        await database.close()
    print("Database Statistics:")
    print("-" * 40)
    for item in counts:
        rows = "?" if item.rows is None else f"{item.rows} rows"
        print(f"  {item.table}: {rows}")


def _bytes(value: int | None) -> str:
    """A byte count in the unit a person reads.

    ``None`` is printed as ``?`` rather than ``0``: the engine did not answer,
    and an operator reading ``0`` would conclude the table is empty.
    """
    if value is None:
        return "?"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TiB"


async def cmd_usage(args: argparse.Namespace) -> None:
    """What the database holds, and what the reader could not learn.

    ``stats`` answers "how many rows"; this answers "how full is the disk",
    which is the question that decides whether a deployment survives the next
    month. The two are different questions and the answers live in different
    places: a row count cannot be converted into bytes, because PostgreSQL
    measures storage the engine's way (TOAST, indexes, free space) and the
    introspector is the only party that knows it.

    Row counts are the planner's estimate, not a ``COUNT(*)``: on a table nobody
    has analyzed since it was created the estimate is the absence of one, and the
    row column then says nothing at all rather than printing a zero that reads as
    "this table is empty".
    """
    from ...controllers.run import RunData
    from ...database import Database
    from ...introspection import CapacityAdvisor

    database = await Database.create()
    try:
        advisor = CapacityAdvisor(database, RunData())
        report = await advisor.advise()
    finally:
        await database.close()

    if getattr(args, "json", False):
        print(json.dumps(report.as_dict(), indent=2))
        return

    if not report.available:
        print(f"Storage is not available: {report.reason}")
        return

    print("Database storage:")
    print("-" * 56)
    if report.database_bytes is not None:
        print(f"  total: {_bytes(report.database_bytes)}")
    if report.runs_added_last_day is not None:
        print(f"  runs stored in the last day: {report.runs_added_last_day}")
    print(f"  pg_trgm: {'installed' if report.trgm_installed else 'not installed'}")
    print()
    for table in report.tables:
        rows = "" if table.rows is None else f"{table.rows} rows"
        print(f"  {table.name:<24} {_bytes(table.bytes):>10}  {rows}")


async def cmd_deliveries(args: argparse.Namespace) -> None:
    """Show webhook deliveries, newest first.

    The ledger is the only place a dropped delivery is visible: when storing
    what a delivery described fails, no run or job row is left behind to
    notice. Each row carries the GitHub ids, so a failing delivery can be
    looked up on GitHub (``delivery_id``) and traced to the run/job it
    described without storing the body.
    """
    from ...controllers import MaintenanceController
    from ...database import Database

    limit = max(1, int(args.limit or 20))
    database = await Database.create()
    try:
        rows = await MaintenanceController(database=database).recent_deliveries(
            unhandled=args.unhandled, stream=args.stream, limit=limit
        )
    finally:
        await database.close()

    if not rows:
        print("No matching deliveries.")
        return
    for row in rows:
        print(
            f"{row.received_at}  {row.event_type}  "
            f"{row.repository_full_name or '-'}  "
            f"run={row.github_run_id or '-'}  job={row.github_job_id or '-'}  "
            f"handled={row.handled}  reason={row.reason or '-'}"
        )
        print(f"  delivery={row.delivery_id or '-'}")


async def cmd_export(args: argparse.Namespace) -> None:
    """Export table data as JSON, read through the table's model.

    The model is the projection of the table this project knows: a column no
    model maps is not exported. The alternative -- asking the driver for
    ``row_to_json`` -- would be the SQL this project does not write.
    """
    from ...controllers import MaintenanceController
    from ...database import Database

    if args.table == "ghat_pat_credentials":
        print(
            "warning: this table stores credentials in plaintext; "
            "treat the output file as a secret.",
            file=sys.stderr,
        )
    database = await Database.create()
    try:
        data = await MaintenanceController(database=database).export_table(args.table)
    finally:
        await database.close()
    if data is None:
        print(f"Unknown table: {args.table}", file=sys.stderr)
        raise SystemExit(1)

    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, default=str)

    print(f"Exported {len(data)} rows to {args.output}")


def main(argv: list[str] | None = None) -> None:
    """CLI entry point."""
    parser = argparse.ArgumentParser(
        prog="rhosocial-github-actions-tracker-db",
        description="GitHub Actions Tracker database management CLI",
    )
    subparsers = parser.add_subparsers(dest="command")

    # init
    init_parser = subparsers.add_parser(
        "init", help="Apply the schema's named queries (creates the database itself)"
    )
    init_parser.add_argument(
        "--no-create-database",
        action="store_true",
        help="Assume the database exists; never create it",
    )
    init_parser.add_argument(
        "--maintenance-db",
        default="postgres",
        help="Existing database to connect through when creating (default: postgres)",
    )

    # schema: print what a deploy applies, never apply it
    schema_parser = subparsers.add_parser(
        "schema",
        help="Print the named queries a deploy applies (no DDL is executed)",
    )
    schema_parser.add_argument(
        "--statements",
        action="store_true",
        help="Print the rendered SQL instead of the backend-CLI commands",
    )

    # ensure-database: the CREATE DATABASE a first deploy needs, and nothing else
    ensure_parser = subparsers.add_parser(
        "ensure-database",
        help="Create the database itself when the server does not have it",
    )
    ensure_parser.add_argument(
        "--maintenance-db",
        default="postgres",
        help="Existing database to connect through when creating (default: postgres)",
    )

    # is-initialized
    is_initialized_parser = subparsers.add_parser(
        "is-initialized",
        help="Exit 0 when every ghat_* table exists, 1 when the schema is absent",
    )
    is_initialized_parser.add_argument(
        "--maintenance-db",
        default="postgres",
        help="Existing database to connect through when checking (default: postgres)",
    )

    # reset
    reset_parser = subparsers.add_parser(
        "reset", help="Drop and recreate every table (no migrations)"
    )
    reset_parser.add_argument(
        "--yes", action="store_true", help="Confirm dropping all ghat_* tables"
    )

    # drop
    drop_parser = subparsers.add_parser(
        "drop", help="Drop the configured database itself (teardown)"
    )
    drop_parser.add_argument("--yes", action="store_true", help="Confirm dropping the database")
    drop_parser.add_argument(
        "--maintenance-db",
        default="postgres",
        help="Existing database to connect through when dropping (default: postgres)",
    )

    # cleanup
    cleanup_parser = subparsers.add_parser("cleanup", help="Cleanup old data")
    cleanup_parser.add_argument(
        "--runs-before", type=str, help="Delete runs before N days (e.g., 90d)"
    )
    cleanup_parser.add_argument(
        "--logs-before", type=str, help="Delete logs before N days (e.g., 365d)"
    )
    cleanup_parser.add_argument(
        "--deliveries-before",
        type=str,
        help="Delete webhook delivery rows before N days (e.g., 30d); the applied "
        "state in runs/jobs is untouched",
    )

    # partitions: the monthly units the log tables are made of
    partitions_parser = subparsers.add_parser(
        "partitions", help="Inspect and maintain the log tables' monthly partitions"
    )
    partitions_parser.add_argument(
        "--ensure", type=int, metavar="N", help="Create this month and the next N months"
    )
    partitions_parser.add_argument(
        "--drop-before",
        type=str,
        metavar="NyM",
        help="Drop every month wholly before this one (e.g. 6m); dry by default",
    )
    partitions_parser.add_argument(
        "--drop-old",
        action="store_true",
        help="After --drop-before's dry run, actually drop",
    )
    partitions_parser.add_argument(
        "--list", action="store_true", help="List each table's partitions with size"
    )
    partitions_parser.add_argument("--json", action="store_true", help="Emit JSON instead of text")

    # backfill-log-times: give rows written before the column their execution's time
    backfill_parser = subparsers.add_parser(
        "backfill-log-times",
        help="Copy the execution's trigger time onto log rows stored before the column",
    )
    backfill_parser.add_argument(
        "--dry-run", action="store_true", help="Report the rows each statement would change"
    )

    # stats
    subparsers.add_parser("stats", help="Show database statistics")

    # usage: what the database weighs, not how many rows it has
    usage_parser = subparsers.add_parser("usage", help="Show database storage usage")
    usage_parser.add_argument("--json", action="store_true", help="Emit JSON instead of text")

    # export
    export_parser = subparsers.add_parser("export", help="Export table data as JSON")
    export_parser.add_argument("--table", required=True, help="Table name")
    export_parser.add_argument("--output", required=True, help="Output file")

    # deliveries: the webhook ledger, where a dropped delivery is only visible.
    deliveries_parser = subparsers.add_parser("deliveries", help="Show webhook deliveries")
    deliveries_parser.add_argument(
        "--unhandled", action="store_true", help="Only deliveries this service did not store"
    )
    deliveries_parser.add_argument(
        "--stream", choices=["workflow_run", "workflow_job"], help="Only this stream"
    )
    deliveries_parser.add_argument("--limit", type=int, default=20, help="Rows to show")

    args = parser.parse_args(argv)

    if args.command is None:
        parser.print_help()
        sys.exit(1)

    from .logging_setup import CliLogging

    previous_logging = CliLogging.configure(verbose=False)
    try:
        if args.command == "init":
            _run(cmd_init(args))
        elif args.command == "schema":
            cmd_schema(args)
        elif args.command == "ensure-database":
            _run(cmd_ensure_database(args))
        elif args.command == "is-initialized":
            _run(cmd_is_initialized(args))
        elif args.command == "reset":
            _run(cmd_reset(args))
        elif args.command == "drop":
            _run(cmd_drop(args))
        elif args.command == "cleanup":
            _run(cmd_cleanup(args))
        elif args.command == "partitions":
            _run(cmd_partitions(args))
        elif args.command == "backfill-log-times":
            _run(cmd_backfill_log_times(args))
        elif args.command == "stats":
            _run(cmd_stats(args))
        elif args.command == "usage":
            _run(cmd_usage(args))
        elif args.command == "export":
            _run(cmd_export(args))
        elif args.command == "deliveries":
            _run(cmd_deliveries(args))
    finally:
        CliLogging.restore(previous_logging)


if __name__ == "__main__":
    main()
