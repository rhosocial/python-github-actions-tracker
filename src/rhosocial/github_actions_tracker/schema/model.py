# src/rhosocial/github_actions_tracker/schema/model.py
"""The schema as data: tables, columns, constraints, indexes.

This module holds *what* the schema is, with no dialect and no SQL text.
:mod:`schema.named_queries` renders it through the Postgres backend's own DDL --
typed statements a deploy applies by dotted name, which is also what a reviewer
reads when reviewing a change. A second, plain-text rendering used to sit beside
it and was deleted with partitioning: it could not express ``PARTITION BY``, and
two renderings that cannot always agree are worse than one.

Keeping the intent as data is what settles the question of whether the
expression system can express this schema: if a feature cannot be described
here, it cannot be rendered there.

Column types are spelled with the small enum below, not with SQL names, because
``SERIAL`` is Postgres-only while ``INTEGER`` and identity are portable; the
renderer decides how to honour ``autoincrement``.

**This schema is pre-production, so it may change shape.** Every table is applied
with ``CREATE TABLE IF NOT EXISTS`` and the project keeps no migrations, which
means a *new* table converges on the next boot while a *changed* table does not:
a running installation keeps the columns it was created with, and nothing reports
the drift. The deployment contract is therefore "an existing database is dropped
and recreated when the schema changes shape" -- verified against the current
installations, which hold no data worth preserving. A column can move between
tables, be renamed, or be dropped; a new *column* on an *existing* table is the
one change that silently does nothing.

An attempt is a first-class entity here rather than an integer on
``ghat_jobs``: a re-run reuses the run id and increments the attempt number, so
the attempt is what a job actually belongs to. ``ghat_jobs.attempt_id`` is a real
foreign key, which is only possible because of the paragraph above.

**A repository is global; access to it is per user.** ``ghat_repositories``
holds one row per GitHub repository, whoever may use it, and
``ghat_user_repositories`` is the access relation: one row per ``(user,
repository)`` pair, unique on that pair. Registering a repository adds the
user's access; unregistering removes only that user's row. The repository, its
webhook secret and its CI history stay -- a delivery for a repository no user
registered is still processed, because tracking and per-user access are
different questions.

**Credential ownership is nullable, and NULL means the operator.**
``ghat_pat_credentials`` carries an optional ``user_id`` pointing at
``ghat_users``. A row without an owner was registered by an operator command
rather than by a person, so it belongs to the deployment and stays visible to
the unscoped path; a user-scoped read returns only that user's
rows. This is exactly the "new column on an existing table" case described
above: an existing deployment keeps its old shape until it is recreated.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from enum import Enum


class ColumnType(str, Enum):
    """Portable column types this schema needs.

    Deliberately small: a schema that uses three types is easier to check than
    one that can spell twelve. Adding a member means updating both renderers.
    """

    SERIAL = "serial"
    INTEGER = "integer"
    BIGINT = "bigint"
    VARCHAR = "varchar"
    TEXT = "text"
    BOOLEAN = "boolean"
    TIMESTAMPTZ = "timestamptz"
    JSONB = "jsonb"
    #: A calendar date with no time and no zone -- what a log bucket is: the
    #: first day of the UTC month a job finished. Deliberately not a timestamp:
    #: a bucket compares by equality, never by ordering within a day.
    DATE = "date"


class OnDelete(str, Enum):
    """Referential action for a foreign key."""

    CASCADE = "CASCADE"
    SET_NULL = "SET NULL"
    RESTRICT = "RESTRICT"


@dataclass(frozen=True)
class Column:
    """One column definition."""

    name: str
    type: ColumnType
    #: ``VARCHAR(n)`` length; ignored by other types.
    length: int | None = None
    nullable: bool = True
    primary_key: bool = False
    unique: bool = False
    #: Default value, as a Python value rather than SQL text.
    #:
    #: ``True``/``False``/``0``/``'main'`` are values the renderers know how to
    #: spell. ``NOW()`` is a *call*, not a value, so it is declared with
    #: :class:`DefaultNow` instead -- the difference has to be in the type,
    #: because a string ``"NOW()"`` reaches SQL as a quoted literal that silently
    #: stops being a timestamp.
    default: bool | int | str | DefaultNow | None = None


@dataclass(frozen=True)
class DefaultNow:
    """The current timestamp, as a default.

    A marker rather than a string so the renderers cannot mistake it for text.
    Postgres spells it ``NOW()``; another backend could spell it
    ``CURRENT_TIMESTAMP``, and the plain-SQL renderer already does.
    """


@dataclass(frozen=True)
class ForeignKey:
    """A single-column foreign key."""

    column: str
    references_table: str
    references_column: str = "id"
    on_delete: OnDelete | None = None


@dataclass(frozen=True)
class UniqueConstraint:
    """A table-level uniqueness constraint over one or more columns."""

    columns: tuple[str, ...]


@dataclass(frozen=True)
class Index:
    """A standalone index over one or more columns."""

    name: str
    columns: tuple[str, ...]
    unique: bool = False
    #: The access method: ``gin`` for the trigram index over log text, unset for
    #: the default btree. A plain btree cannot accelerate ``LIKE '%needle%'``
    #: because it has no ordering to exploit, which is why the accelerator is a
    #: different index type rather than another btree.
    method: str | None = None
    #: The operator class the index is built for. ``gin_trgm_ops`` is what makes
    #: a trigram index answer substring matches; it is a property of the index,
    #: not of the queries against it.
    opclass: str | None = None
    #: Whether a UNIQUE index treats NULL as equal to NULL. PostgreSQL's default
    #: is the opposite (every NULL is distinct), which silently disables a
    #: dedupe key that has a nullable column in it -- the capture queue keys a
    #: run-level row by ``(kind, run_id, NULL)`` and two of those would not
    #: collide. Only meaningful together with ``unique``.
    nulls_not_distinct: bool = False


@dataclass(frozen=True)
class Table:
    """One table, with everything needed to create it."""

    name: str
    columns: tuple[Column, ...]
    foreign_keys: tuple[ForeignKey, ...] = ()
    unique_constraints: tuple[UniqueConstraint, ...] = ()
    indexes: tuple[Index, ...] = ()
    #: How the table is partitioned, when it is. A partitioned table cannot be
    #: created empty and filled by ``ALTER`` -- it has to be declared as one --
    #: and provisioning is the only place that knows the whole schema, so this
    #: is where the shape belongs.
    partition: PartitionSpec | None = None


@dataclass(frozen=True)
class PartitionSpec:
    """A range partition over one column, by calendar month.

    The single partition this schema needs: log rows land in the month their
    *execution was triggered*, and a month is then a unit that can be dropped in
    one metadata operation instead of deleted row by row and vacuumed.
    ``column`` is the timestamp column the range is over, and the month a row
    belongs to is read off that timestamp.

    The renderer adds the partition column to every unique and primary key: a
    partitioned table requires the partition key to be part of each one, and the
    uniqueness that survives is the same uniqueness it replaces (the trigger time
    is a function of the row's own parent, so ``(job_id, attempt_created_at)``
    means what ``(job_id)`` meant).
    """

    column: str


def partition_name(table: str, bucket: date) -> str:
    """The partition a table uses for one bucket: ``<table>_YYYY_MM``.

    A name derived from the table and the month rather than stored anywhere, so
    ``--ensure``, ``--list`` and the read path cannot disagree about which
    partition a month lives in. The bounds are month-aligned instants even when
    the column is a timestamp: a partition is still *a month*.
    """
    return f"{table}_{bucket:%Y_%m}"


@dataclass(frozen=True)
class Schema:
    """A set of tables plus the names this schema used to have."""

    tables: tuple[Table, ...]
    #: Retired table names. A reset drops them so an upgraded database leaves no
    #: orphans behind; this project keeps no migrations.
    legacy_tables: tuple[str, ...] = ()
    #: Provider-owned tables, appended by the provider registry.
    provider_tables: tuple[Table, ...] = ()

    def all_tables(self) -> tuple[Table, ...]:
        """Core then provider tables, in creation order."""
        return (*self.tables, *self.provider_tables)

    def table(self, name: str) -> Table:
        """The table called ``name``.

        A lookup rather than a second list of names: the declarations above stay
        the only list, and a name that is not there is an error instead of a
        statement that silently applies nothing.

        Raises:
            KeyError: No table has that name.
        """
        for table in self.all_tables():
            if table.name == name:
                return table
        raise KeyError(f"no table named '{name}' in the schema")

    def index(self, name: str) -> tuple[Table, Index]:
        """The table and index called ``name``.

        An index is declared on its table, so the table comes back with it: the
        statement needs both, and a caller that had to search again could
        disagree about which table owns the name.

        Raises:
            KeyError: No table declares an index of that name.
        """
        for table in self.all_tables():
            for index in table.indexes:
                if index.name == name:
                    return table, index
        raise KeyError(f"no index named '{name}' in the schema")

    def table_names(self) -> tuple[str, ...]:
        """Every table, in creation order."""
        return tuple(table.name for table in self.all_tables())

    def index_names(self) -> tuple[str, ...]:
        """Every index, in declaration order (table by table)."""
        return tuple(index.name for table in self.all_tables() for index in table.indexes)

    def partitioned_tables(self) -> tuple[str, ...]:
        """Every partitioned table, in declaration order."""
        return tuple(table.name for table in self.all_tables() if table.partition is not None)

    def drop_order(self) -> tuple[str, ...]:
        """Table names in safe teardown order: dependants before their parents.

        The order is written down rather than inferred from the foreign keys,
        because a schema diff is easier to review when the sequence is explicit
        -- and because a reset must also drop tables whose keys are gone.
        """
        return (
            # No foreign keys: it can be dropped at any point.
            "ghat_webhook_delivery",
            "ghat_capture_jobs",
            "ghat_delegated_link_uses",
            "ghat_delegated_links",
            "ghat_delegation_events",
            "ghat_task_events",
            "ghat_user_tasks",
            "ghat_job_logs",
            "ghat_step_logs",
            "ghat_steps",
            # A job's foreign key points at its attempt, so the job goes first.
            "ghat_jobs",
            "ghat_run_attempts",
            "ghat_workflow_runs",
            "ghat_workflows",
            "ghat_repository_bindings",
            "ghat_repo_webhook_secrets",
            "ghat_user_repositories",
            "ghat_credential_repository_capabilities",
            "ghat_repositories",
            "ghat_user_tombstones",
            "ghat_users",
            "ghat_pat_credentials",
        )


# ---------------------------------------------------------------------------
# The schema itself
# ---------------------------------------------------------------------------

_SERIAL = Column("id", ColumnType.SERIAL, primary_key=True, nullable=False)
_TIMESTAMP_CREATED = Column(
    "created_at", ColumnType.TIMESTAMPTZ, nullable=False, default=DefaultNow()
)
_TIMESTAMP_UPDATED = Column(
    "updated_at", ColumnType.TIMESTAMPTZ, nullable=False, default=DefaultNow()
)

CORE_SCHEMA = Schema(
    legacy_tables=("ghat_github_tokens",),
    tables=(
        Table(
            # The local user directory. A person is keyed by the stable OAuth
            # identity pair (issuer, subject), never by a token string, an
            # email or a session id: a token is rotated and revoked, an email
            # can change, a session ends -- the pair survives a re-authorization
            # and is what keeps a user's data from being orphaned.
            #
            # UNIQUE(issuer, subject) is not decoration: it is what makes a
            # concurrent first sighting insert exactly one row. The resolver
            # relies on the violation to recover (find_one_or_create re-reads
            # the winner), so without it two rows would exist for one person.
            #
            # disabled_at is an event time, not a flag: the row is still
            # resolved for a disabled user (the caller decides what that
            # means); only access policy may refuse.
            #
            # It comes first because two tables below point their user_id at
            # it -- the repository-access relation and the credential table: a
            # foreign key needs its target to already exist, and the renderer
            # creates tables in this order.
            name="ghat_users",
            columns=(
                _SERIAL,
                Column("issuer", ColumnType.VARCHAR, length=255, nullable=False),
                Column("subject", ColumnType.VARCHAR, length=255, nullable=False),
                Column("disabled_at", ColumnType.TIMESTAMPTZ),
                _TIMESTAMP_CREATED,
                _TIMESTAMP_UPDATED,
            ),
            unique_constraints=(UniqueConstraint(("issuer", "subject")),),
        ),
        Table(
            # What is left after a user asks to be deleted: a one-way
            # fingerprint of their identity pair, so the next token with the
            # same (iss, sub) cannot silently recreate the account. It has no
            # foreign key to ghat_users on purpose -- the user row is gone, and
            # linking the tombstone back would keep the erased identity.
            name="ghat_user_tombstones",
            columns=(
                _SERIAL,
                Column("identity_hash", ColumnType.VARCHAR, length=64, nullable=False, unique=True),
                _TIMESTAMP_CREATED,
                _TIMESTAMP_UPDATED,
            ),
        ),
        Table(
            # Global, not per user: one row per GitHub repository, however many
            # people registered access to it. It deliberately has no owner
            # column -- an owner would say "this repository belongs to one
            # person", which is the shape that made a second user's access
            # impossible to express without moving the row.
            name="ghat_repositories",
            columns=(
                _SERIAL,
                Column("github_repo_id", ColumnType.BIGINT, nullable=False, unique=True),
                Column("full_name", ColumnType.VARCHAR, length=255, nullable=False),
                Column("owner", ColumnType.VARCHAR, length=100, nullable=False),
                Column("name", ColumnType.VARCHAR, length=100, nullable=False),
                Column("is_private", ColumnType.BOOLEAN, default=False),
                Column("default_branch", ColumnType.VARCHAR, length=100, default="main"),
                _TIMESTAMP_CREATED,
                _TIMESTAMP_UPDATED,
            ),
        ),
        Table(
            # Which users may operate on which repositories. Registration is
            # per-user access, not tracking: the repository above exists (and
            # its webhooks are processed) whether or not anyone registered it.
            #
            # UNIQUE(user_id, repository_id) is the race referee for two
            # concurrent registrations of the same pair (find_one_or_create
            # recovers from the violation by re-reading), and it is also the
            # lookup index of "may this user use this repository?".
            #
            # CASCADE on both keys: the row is access, so it has no meaning
            # once either end is gone. registered_at is the row's only time --
            # it is a fact ("this access began"), never updated.
            name="ghat_user_repositories",
            columns=(
                _SERIAL,
                Column("user_id", ColumnType.INTEGER, nullable=False),
                Column("repository_id", ColumnType.INTEGER, nullable=False),
                Column(
                    "registered_at",
                    ColumnType.TIMESTAMPTZ,
                    nullable=False,
                    default=DefaultNow(),
                ),
            ),
            foreign_keys=(
                ForeignKey("user_id", "ghat_users", on_delete=OnDelete.CASCADE),
                ForeignKey("repository_id", "ghat_repositories", on_delete=OnDelete.CASCADE),
            ),
            unique_constraints=(UniqueConstraint(("user_id", "repository_id")),),
            # The unique key serves user-first lookups; this one serves the
            # reverse question ("who registered this repository?") and the
            # cascade when a repository is dropped.
            indexes=(Index("idx_user_repositories_repository", ("repository_id",)),),
        ),
        Table(
            name="ghat_repository_bindings",
            columns=(
                _SERIAL,
                Column("repository_id", ColumnType.INTEGER, nullable=False),
                Column("provider_kind", ColumnType.VARCHAR, length=32, nullable=False),
                Column("provider_ref", ColumnType.BIGINT, nullable=False),
                _TIMESTAMP_CREATED,
                _TIMESTAMP_UPDATED,
            ),
            foreign_keys=(
                ForeignKey("repository_id", "ghat_repositories", on_delete=OnDelete.CASCADE),
            ),
            # One credential per repository: two providers can never both answer.
            unique_constraints=(UniqueConstraint(("repository_id",)),),
            indexes=(Index("idx_bindings_provider", ("provider_kind", "provider_ref")),),
        ),
        Table(
            name="ghat_repo_webhook_secrets",
            columns=(
                _SERIAL,
                Column("repository_id", ColumnType.INTEGER, nullable=False),
                # Plaintext by design, for the same reason the PAT is; see
                # models/webhook_secret.py for the trade-off.
                Column("secret", ColumnType.VARCHAR, length=255, nullable=False),
                # pushed / pending_user / unknown -- who put it on GitHub.
                Column(
                    "state",
                    ColumnType.VARCHAR,
                    length=20,
                    nullable=False,
                    default="pending_user",
                ),
                # GitHub's hook id once we created one; NULL for a hand-made hook.
                Column("webhook_id", ColumnType.BIGINT),
                _TIMESTAMP_CREATED,
                _TIMESTAMP_UPDATED,
            ),
            foreign_keys=(
                ForeignKey("repository_id", "ghat_repositories", on_delete=OnDelete.CASCADE),
            ),
            # One secret per repository: GitHub has one hook pointing at us, and a
            # second row would make "which key verifies this delivery?" ambiguous.
            unique_constraints=(UniqueConstraint(("repository_id",)),),
        ),
        Table(
            name="ghat_workflows",
            columns=(
                _SERIAL,
                Column("repository_id", ColumnType.INTEGER, nullable=False),
                Column("workflow_id", ColumnType.BIGINT, nullable=False),
                Column("name", ColumnType.VARCHAR, length=255, nullable=False),
                Column("path", ColumnType.VARCHAR, length=500, nullable=False),
                Column("state", ColumnType.VARCHAR, length=20, default="active"),
                _TIMESTAMP_CREATED,
                _TIMESTAMP_UPDATED,
            ),
            foreign_keys=(
                ForeignKey("repository_id", "ghat_repositories", on_delete=OnDelete.CASCADE),
            ),
            # Both halves of `RunController.store_workflow`'s lookup are keys,
            # not hints: the id when the payload carries one, the path when it
            # does not (`workflow_id = 0` marks a row whose id was never
            # learned). Without the path half declared, two rows at one path
            # make the lookup's answer depend on the query plan -- and the
            # concurrent insert of the two rows raises nothing for
            # `find_one_or_create` to recover from.
            unique_constraints=(
                UniqueConstraint(("repository_id", "workflow_id")),
                UniqueConstraint(("repository_id", "path")),
            ),
            indexes=(Index("idx_workflows_repository", ("repository_id",)),),
        ),
        Table(
            name="ghat_workflow_runs",
            columns=(
                _SERIAL,
                Column("workflow_id", ColumnType.INTEGER, nullable=False),
                Column("github_run_id", ColumnType.BIGINT, nullable=False),
                Column("run_number", ColumnType.INTEGER, nullable=False),
                # Cached PR attribution; NULL means unknown, never "no PR".
                Column("pr_number", ColumnType.INTEGER),
                Column("event", ColumnType.VARCHAR, length=50, nullable=False),
                Column("branch", ColumnType.VARCHAR, length=255, nullable=False),
                Column("commit_sha", ColumnType.VARCHAR, length=40, nullable=False),
                Column("commit_message", ColumnType.TEXT),
                # GitHub's own title for this run: the commit subject on a push,
                # ``title #123`` on a pull request. It is what a caller reads to
                # tell two runs of one commit apart, and it costs one field.
                Column("display_title", ColumnType.VARCHAR, length=200, default=""),
                # The repository the code came from. Differs from the subscribed
                # repository for a fork pull request, which explains a missing
                # commit or missing secrets without another GitHub call.
                Column("head_repo", ColumnType.VARCHAR, length=255, default=""),
                # The commit's own timestamp / author. Distinct from the run's
                # ``created_at`` (when CI started) and from ``actor`` (who
                # triggered it): a run can sit on a three-day-old commit.
                Column("commit_time", ColumnType.TIMESTAMPTZ),
                Column("commit_author", ColumnType.VARCHAR, length=255, default=""),
                # Target branch of the pull request, when the run has one.
                Column("base_ref", ColumnType.VARCHAR, length=255, default=""),
                Column("actor", ColumnType.VARCHAR, length=100),
                # Last webhook delivery that touched this row: the push-channel
                # health signal.
                Column("webhook_received_at", ColumnType.TIMESTAMPTZ),
                _TIMESTAMP_CREATED,
                _TIMESTAMP_UPDATED,
            ),
            foreign_keys=(
                ForeignKey("workflow_id", "ghat_workflows", on_delete=OnDelete.RESTRICT),
            ),
            unique_constraints=(UniqueConstraint(("workflow_id", "github_run_id")),),
            indexes=(
                Index("idx_runs_workflow", ("workflow_id",)),
                # "did this commit pass?" must be a local lookup.
                Index("idx_runs_commit", ("commit_sha",)),
                Index("idx_runs_pr", ("pr_number",)),
            ),
        ),
        Table(
            name="ghat_run_attempts",
            columns=(
                _SERIAL,
                Column("run_id", ColumnType.INTEGER, nullable=False),
                # GitHub's attempt number, unique per run: a re-run increments it
                # while reusing the run id, so the pair is the natural key.
                Column("attempt_number", ColumnType.INTEGER, nullable=False, default=1),
                Column("status", ColumnType.VARCHAR, length=20, default="queued"),
                Column("conclusion", ColumnType.VARCHAR, length=20),
                # Who triggered this attempt: a re-run can be started by someone
                # other than the run's original author.
                Column("actor", ColumnType.VARCHAR, length=100),
                # GitHub's ``run_started_at`` / ``completed_at`` for this
                # attempt. Per execution, so they live here and not on the run.
                Column("started_at", ColumnType.TIMESTAMPTZ),
                Column("completed_at", ColumnType.TIMESTAMPTZ),
                # GitHub's own ``created_at`` / ``updated_at`` for this attempt.
                # Prefixed so they cannot be confused with the table's own
                # timestamps: the wall-clock of the attempt is not the wall-clock
                # of the row.
                Column("github_created_at", ColumnType.TIMESTAMPTZ),
                Column("github_updated_at", ColumnType.TIMESTAMPTZ),
                _TIMESTAMP_CREATED,
                _TIMESTAMP_UPDATED,
            ),
            foreign_keys=(ForeignKey("run_id", "ghat_workflow_runs", on_delete=OnDelete.CASCADE),),
            # One row per execution of the run; a re-run must overwrite, not add.
            unique_constraints=(UniqueConstraint(("run_id", "attempt_number")),),
            indexes=(Index("idx_attempts_run", ("run_id",)),),
        ),
        Table(
            # A job belongs to an *attempt*, not to a run. GitHub reuses the run
            # id when a run is re-run and issues new job ids, so the attempt is
            # what a job actually hangs off -- and ``run_id`` is deliberately
            # absent: an attempt determines exactly one run, so carrying it here
            # would be a BCNF violation (``attempt_id -> run_id`` with
            # ``attempt_id`` not a superkey), leaving the two foreign keys free to
            # disagree. "The jobs of this run" is a two-hop read through
            # :meth:`ghat_run_attempts`; see ``WorkflowRun.jobs_of_attempt``.
            name="ghat_jobs",
            columns=(
                _SERIAL,
                # GitHub job ids are globally unique -- measured: attempt 1 of a
                # re-run used 121451607060, attempt 2 used 121481098854 -- so
                # this alone determines the row; the composite below is kept
                # because it makes the upsert lookup obvious.
                Column("github_job_id", ColumnType.BIGINT, nullable=False),
                Column("attempt_id", ColumnType.INTEGER, nullable=False),
                Column("name", ColumnType.VARCHAR, length=255, nullable=False),
                Column("status", ColumnType.VARCHAR, length=20, default="queued"),
                Column("conclusion", ColumnType.VARCHAR, length=20),
                Column("runner_name", ColumnType.VARCHAR, length=100),
                Column("started_at", ColumnType.TIMESTAMPTZ),
                Column("completed_at", ColumnType.TIMESTAMPTZ),
                _TIMESTAMP_CREATED,
                _TIMESTAMP_UPDATED,
            ),
            foreign_keys=(
                ForeignKey("attempt_id", "ghat_run_attempts", on_delete=OnDelete.CASCADE),
            ),
            unique_constraints=(UniqueConstraint(("attempt_id", "github_job_id")),),
            indexes=(Index("idx_jobs_attempt", ("attempt_id",)),),
        ),
        Table(
            name="ghat_steps",
            columns=(
                _SERIAL,
                Column("job_id", ColumnType.INTEGER, nullable=False),
                Column("github_step_id", ColumnType.BIGINT, nullable=False),
                Column("name", ColumnType.VARCHAR, length=255, nullable=False),
                Column("status", ColumnType.VARCHAR, length=20, default="queued"),
                Column("conclusion", ColumnType.VARCHAR, length=20),
                Column("number", ColumnType.INTEGER, nullable=False),
                Column("started_at", ColumnType.TIMESTAMPTZ),
                Column("completed_at", ColumnType.TIMESTAMPTZ),
                _TIMESTAMP_CREATED,
                _TIMESTAMP_UPDATED,
            ),
            foreign_keys=(ForeignKey("job_id", "ghat_jobs", on_delete=OnDelete.CASCADE),),
            unique_constraints=(UniqueConstraint(("job_id", "github_step_id")),),
            indexes=(Index("idx_steps_job", ("job_id",)),),
        ),
        Table(
            # What one step printed, when it was captured. One row per step at
            # most; the absence of a row is the normal case for a step whose run
            # finished more than about an hour ago, because GitHub keeps the
            # per-step files in the log archive for roughly that long and then
            # rewrites the archive flat. Nothing can be recovered afterwards, so
            # the missing row is an answer rather than a gap to fill later.
            #
            # Same one-to-one convention as ``ghat_job_logs``: the optional side is
            # the absence of a row, never a nullable pointer on ``ghat_steps`` --
            # a pointer would make the tables reference each other and force a
            # NULL update every time a log is purged.
            #
            # No chunking and no per-step text cap here; the archive's own file
            # is the unit, measured at 4KB median / 253KB largest for a 12-job
            # matrix run.
            name="ghat_step_logs",
            columns=(
                _SERIAL,
                # UNIQUE is what makes this 1:1 rather than 1:N.
                Column("step_id", ColumnType.INTEGER, nullable=False, unique=True),
                Column("log_content", ColumnType.TEXT, nullable=False),
                # Denormalised at write time for the same reason as the job log:
                # "how many lines" is asked far more often than the text is read.
                Column("line_count", ColumnType.INTEGER, nullable=False, default=0),
                # When the archive was read. Steps of one run share a value,
                # which is what makes "these came from one capture" visible.
                Column("fetched_at", ColumnType.TIMESTAMPTZ),
                #: When the execution this log belongs to was triggered --
                #: ``ghat_run_attempts.github_created_at``, copied verbatim at
                #: capture time. Every read asks for it: it is the address of the
                #: row, and the partition it lives in.
                #:
                #: NOT NULL because the table is partitioned by it: a partitioned
                #: table refuses a row whose partition key is null.
                #:
                #: Why the *run's* time and not the time the log arrived: a log
                #: can only be captured after its run finished, but how long
                #: after is not controllable -- GitHub keeps the per-step files
                #: for about an hour, a capture can be retried, and a backfill
                #: can arrive weeks later. Partitioning by arrival would file
                #: one run's logs under months that have nothing to do with the
                #: run, and a month's drop would take rows the run's own month
                #: still owns. The trigger time is stable, it is known to every
                #: query (a read starts from the run), and it never changes.
                Column("attempt_created_at", ColumnType.TIMESTAMPTZ, nullable=False),
                _TIMESTAMP_CREATED,
                _TIMESTAMP_UPDATED,
            ),
            foreign_keys=(ForeignKey("step_id", "ghat_steps", on_delete=OnDelete.CASCADE),),
            # The lookup is always (step, month): the pair is the address, and an
            # index on ``step_id`` alone cannot serve a query that also names the
            # bucket -- it would filter the bucket after finding the row.
            indexes=(Index("idx_step_logs_step", ("step_id", "attempt_created_at")),),
            partition=PartitionSpec(column="attempt_created_at"),
        ),
        Table(
            # One log document per *job* -- GitHub's own bulk export packages
            # them this way (the run archive holds one file per job), and there
            # is no per-step endpoint on github.com. No chunking: a whole log
            # lives in one row, which PostgreSQL TOASTes out of line and
            # compressed -- a real 3.4MB log measured 376KB on disk and 223ms to
            # write, against 1489ms for the 33 sequential inserts chunking used
            # to cost.
            #
            # The "optional" side of this 1:1 is the *absence of a row*, not a
            # nullable ``ghat_jobs.log_id``. A column on the job would have to be
            # nulled every time a log is purged, and it would make the two
            # tables reference each other -- a cyclic foreign key, which forces
            # an insert order and makes ON DELETE CASCADE ambiguous. Here the
            # job is untouched by a log deletion, and deleting the job still
            # takes its log with it.
            name="ghat_job_logs",
            columns=(
                _SERIAL,
                # UNIQUE is what makes this 1:1 rather than 1:N, and it is a
                # candidate key in its own right.
                Column("job_id", ColumnType.INTEGER, nullable=False, unique=True),
                Column("log_content", ColumnType.TEXT, nullable=False),
                # Denormalised from the stored text at write time: "how many
                # lines does this log have" is asked far more often than the text
                # is read, and counting them means reading the text.
                Column("line_count", ColumnType.INTEGER, nullable=False, default=0),
                # When GitHub last handed us this text, so a caller can tell a
                # fresh log from one fetched before a re-run superseded it.
                Column("fetched_at", ColumnType.TIMESTAMPTZ),
                #: The trigger time of the execution this log belongs to --
                #: ``ghat_run_attempts.github_created_at``, written by the store
                #: path. NOT NULL because the table is partitioned by it; see
                #: ``ghat_step_logs.attempt_created_at`` for why the run's time
                #: and not the arrival's.
                Column("attempt_created_at", ColumnType.TIMESTAMPTZ, nullable=False),
                _TIMESTAMP_CREATED,
                _TIMESTAMP_UPDATED,
            ),
            foreign_keys=(ForeignKey("job_id", "ghat_jobs", on_delete=OnDelete.CASCADE),),
            indexes=(
                # (job, month) is the address; see ``ghat_step_logs``.
                Index("idx_job_logs_job", ("job_id", "attempt_created_at")),
                # The accelerator for "which job printed this": a trigram index
                # over the merged document. The access method and the operator
                # class are declared here and rendered by the named query
                # (``create_index``): a GIN index needs an operator class on the
                # column (``gin_trgm_ops``) to answer substring matches, and the
                # head's Postgres index statement takes both as typed arguments,
                # so the declaration is the whole definition. It is on the
                # *parent*, so PostgreSQL builds it on every partition and keeps
                # it in step as months attach and detach.
                #
                # Only this table: the merged document is the full text, so a
                # second index over the step split would double the size and add
                # nothing searchable. It costs roughly the size of the text
                # itself -- a real number on a small plan, and one the README
                # discloses.
                Index("idx_job_logs_trgm", ("log_content",), method="gin", opclass="gin_trgm_ops"),
            ),
            partition=PartitionSpec(column="attempt_created_at"),
        ),
        Table(
            # One row per webhook delivery that reached the receiver. Transport
            # evidence, separate from the resource state in ghat_workflow_runs /
            # ghat_jobs: the two GitHub event streams are distinguished by
            # event_type rather than by two near-identical tables, and no
            # payload is copied -- delivery_id fetches it back from GitHub.
            name="ghat_webhook_delivery",
            columns=(
                _SERIAL,
                # X-GitHub-Delivery. NOT unique: a redelivery re-sends the same
                # id, and that second arrival is what is_redelivery records.
                Column("delivery_id", ColumnType.VARCHAR, length=64, nullable=False),
                Column("event_type", ColumnType.VARCHAR, length=32, nullable=False),
                Column("received_at", ColumnType.TIMESTAMPTZ, nullable=False, default=DefaultNow()),
                Column("repository_full_name", ColumnType.VARCHAR, length=255),
                Column("action", ColumnType.VARCHAR, length=32),
                # Both ids are nullable: a signature failure carries none, and a
                # job delivery carries both.
                Column("github_run_id", ColumnType.BIGINT),
                Column("github_job_id", ColumnType.BIGINT),
                Column("handled", ColumnType.BOOLEAN, nullable=False, default=False),
                Column("reason", ColumnType.VARCHAR, length=64),
                Column("is_redelivery", ColumnType.BOOLEAN, nullable=False, default=False),
                _TIMESTAMP_CREATED,
                _TIMESTAMP_UPDATED,
            ),
            indexes=(
                # The health signal: newest delivery per stream, and the count
                # within a time window.
                Index("idx_delivery_stream_time", ("event_type", "received_at")),
                # Redelivery detection and "what happened to this delivery?".
                Index("idx_delivery_delivery_id", ("delivery_id",)),
                Index("idx_delivery_run", ("github_run_id",)),
            ),
        ),
        Table(
            # One row per unit of log-capture work, so the work survives the
            # process that accepted it. The webhook only enqueues (one insert)
            # and answers GitHub; a worker anywhere claims the row under a lease
            # and does the download outside any database connection.
            #
            # Nothing here holds log text. The payload is a pair of GitHub ids
            # plus the local repository id -- enough to resolve the credential
            # and the rows at execution time, and nothing that grows with a log.
            #
            # run_id / job_id are GitHub's ids (BIGINT, globally unique), not
            # local row ids: a delivery may name a run before this database has
            # adopted it, and the worker resolves the row when it executes.
            # job_id is NULL for a run-level archive -- which is why the dedupe
            # key is a UNIQUE index with NULLS NOT DISTINCT: PostgreSQL's default
            # treats every NULL as distinct and would let two run-level rows for
            # one run coexist.
            #
            # repository_id is the local row (INTEGER, like every other local
            # key): it is how the worker finds the repository-level service
            # credential without ever touching a user token.
            name="ghat_capture_jobs",
            columns=(
                _SERIAL,
                # job_log | run_archive
                Column("kind", ColumnType.VARCHAR, length=32, nullable=False),
                Column("run_id", ColumnType.BIGINT, nullable=False),
                Column("job_id", ColumnType.BIGINT),
                Column("repository_id", ColumnType.INTEGER, nullable=False),
                # pending | leased | done | failed | dropped | cancelled
                Column("state", ColumnType.VARCHAR, length=16, nullable=False, default="pending"),
                # Claims so far. Incremented at claim time, so a crash counts too.
                Column("attempts", ColumnType.INTEGER, nullable=False, default=0),
                # Earliest time the row may be claimed again: set on enqueue and
                # pushed forward by the exponential backoff of a failure.
                Column("not_before", ColumnType.TIMESTAMPTZ, nullable=False, default=DefaultNow()),
                # Who holds the row: <instance>:<pid>:<rand>. NULL when free.
                Column("lease_owner", ColumnType.VARCHAR, length=255),
                Column("lease_expires", ColumnType.TIMESTAMPTZ),
                Column("heartbeat_at", ColumnType.TIMESTAMPTZ),
                # Cooperative cancellation, written by an admin surface and read
                # by the worker at its checkpoints.
                Column("cancel_requested", ColumnType.BOOLEAN, nullable=False, default=False),
                # The wall-clock budget of one execution, fixed at claim time.
                Column("deadline", ColumnType.TIMESTAMPTZ),
                # A terminal reason code -- never log text. "credential_unavailable"
                # and "capture_closed" are the two an operator acts on differently.
                Column("last_reason", ColumnType.VARCHAR, length=64),
                _TIMESTAMP_CREATED,
                Column("finished_at", ColumnType.TIMESTAMPTZ),
            ),
            foreign_keys=(
                ForeignKey("repository_id", "ghat_repositories", on_delete=OnDelete.CASCADE),
            ),
            indexes=(
                # The claim query: the oldest claimable row of a state.
                Index("idx_capture_jobs_state", ("state", "not_before")),
                # Dedupe (a fresh done row) and the retention cleanup.
                Index("idx_capture_jobs_finished", ("finished_at",)),
                # The target key: one row per run/job, whatever its state, with
                # NULL job_id equal to NULL. See the table comment.
                Index(
                    "uq_capture_jobs_target",
                    ("kind", "run_id", "job_id"),
                    unique=True,
                    nulls_not_distinct=True,
                ),
            ),
        ),
        Table(
            # One row per one-time delegated link. The MCP process issues a
            # link and the Web process handles it (decision, execution), so the
            # record cannot live in either process's memory: this table is the
            # shared ground.
            #
            # The token is an unguessable uuid4 hex, not a signed token -- the
            # holder of the row verifies by lookup. A decision is one
            # conditional UPDATE (``state = 'approved' WHERE state = 'pending'``),
            # which is atomic on its own: exactly one of several racing
            # processes wins, without a transaction or a lock held by the app.
            # Execution counts up under the same rule, bounded by
            # max_executions.
            #
            # payload is the link's private fields (a repository name, for
            # example) as opaque JSON: the web page reads them, the MCP channel
            # never echoes them. approved_params is what the decider confirmed,
            # pinned by approved_params_digest so execution compares against it
            # rather than against whatever the caller sends later. No credential
            # is ever stored here -- the link authorises an action, it does not
            # carry a secret.
            name="ghat_delegated_links",
            columns=(
                _SERIAL,
                # The uuid the URL carries. Unique, never reused.
                Column("token", ColumnType.VARCHAR, length=64, nullable=False),
                # The registered use this link was issued for.
                Column("purpose", ColumnType.VARCHAR, length=64, nullable=False),
                # The subject the link is bound to, when the usage binds one.
                Column("subject", ColumnType.VARCHAR, length=255),
                # once | session_window. Every delegated link binds a subject;
                # a windowed link is authorised by that subject's session on
                # each use, not by the token.
                Column(
                    "mode",
                    ColumnType.VARCHAR,
                    length=16,
                    nullable=False,
                    default="once",
                ),
                Column("max_uses", ColumnType.INTEGER),
                Column("uses", ColumnType.INTEGER, nullable=False, default=0),
                # Set by an operator; no further use or decision.
                Column("revoked_at", ColumnType.TIMESTAMPTZ),
                # Opaque JSON fields carried from issue to decision.
                Column("payload", ColumnType.JSONB, nullable=False),
                # The reason snapshot: codes, labels per locale and the
                # catalogue version, from the purpose's closed vocabulary.
                # Absent for a purpose that has no vocabulary.
                Column("reasons", ColumnType.JSONB),
                # pending | approved | denied | executed | completed | failed |
                # cancelled. Expiry is derived from expires_at /
                # grant_expires_at, never stored. An unknown value reads as expired.
                Column("state", ColumnType.VARCHAR, length=16, nullable=False, default="pending"),
                Column("expires_at", ColumnType.TIMESTAMPTZ, nullable=False),
                # Who asked for the action, as the issuing process resolved them.
                Column("requester", ColumnType.VARCHAR, length=255),
                # The decision taken: approved | denied | cancelled. Not the
                # lifecycle state: an approved link's decision stays approved
                # while its state moves through executed and completed.
                Column("decision", ColumnType.VARCHAR, length=16),
                Column("decided_at", ColumnType.TIMESTAMPTZ),
                # Who decided, as the deciding process resolved them.
                Column("decided_subject", ColumnType.VARCHAR, length=255),
                # The confirmed parameters and their digest, written together.
                Column("approved_params", ColumnType.JSONB),
                Column("approved_params_digest", ColumnType.VARCHAR, length=64),
                # The approval's own deadline, distinct from the link's.
                Column("grant_expires_at", ColumnType.TIMESTAMPTZ),
                # Executions used so far, and the ceiling this grant allows.
                Column("executions", ColumnType.INTEGER, nullable=False, default=0),
                Column("max_executions", ColumnType.INTEGER, nullable=False, default=1),
                Column("executed_at", ColumnType.TIMESTAMPTZ),
                # When the link reached a terminal state.
                Column("finished_at", ColumnType.TIMESTAMPTZ),
                # A stable failure code -- never free text.
                Column("error_code", ColumnType.VARCHAR, length=64),
                # The server's bounded, secret-free explanation of the code.
                Column("error_message", ColumnType.VARCHAR, length=512),
                # none | inline | link: how the result is exposed.
                Column(
                    "result_mode",
                    ColumnType.VARCHAR,
                    length=16,
                    nullable=False,
                    default="none",
                ),
                Column("result_payload", ColumnType.JSONB),
                Column("result_expires_at", ColumnType.TIMESTAMPTZ),
                Column("result_viewed_at", ColumnType.TIMESTAMPTZ),
                Column("cancelled_at", ColumnType.TIMESTAMPTZ),
                # The MCP conversation a URL elicitation for this link was
                # actually delivered on. Written after the host answered, never
                # rewritten: only that conversation is owed a completion
                # notification, and only once (the next column is its claim).
                Column("elicitation_session", ColumnType.VARCHAR, length=64),
                Column("elicitation_notified_at", ColumnType.TIMESTAMPTZ),
                _TIMESTAMP_CREATED,
            ),
            indexes=(
                # Lookup by the token in the URL; also the single-use guard.
                Index("uq_delegated_links_token", ("token",), unique=True),
                # Cleanup of dead links.
                Index("idx_delegated_links_expires", ("expires_at",)),
            ),
        ),
        Table(
            # One row per use of a session_window link. The link row counts
            # uses; this table says who did what and how it ended. token is not
            # a foreign key for the same reason as the event trail: sweeping a
            # dead link must not erase its use history.
            name="ghat_delegated_link_uses",
            columns=(
                _SERIAL,
                Column("token", ColumnType.VARCHAR, length=64, nullable=False),
                Column("subject", ColumnType.VARCHAR, length=255, nullable=False),
                Column("action", ColumnType.VARCHAR, length=64, nullable=False),
                Column("params_digest", ColumnType.VARCHAR, length=64, nullable=False),
                # started | completed | failed
                Column(
                    "state",
                    ColumnType.VARCHAR,
                    length=16,
                    nullable=False,
                    default="started",
                ),
                Column("error_code", ColumnType.VARCHAR, length=64),
                Column("error_message", ColumnType.VARCHAR, length=512),
                _TIMESTAMP_CREATED,
                Column("finished_at", ColumnType.TIMESTAMPTZ),
            ),
            indexes=(
                Index("idx_link_uses_token", ("token", "id")),
                Index("idx_link_uses_subject", ("subject", "created_at")),
            ),
        ),
        Table(
            # The link's trail: one row per event, appended next to the link
            # rather than folded into it. The link row answers "what is it now";
            # this table answers "what happened", which an overwritten state
            # cannot. Append-only in intent: no update path, no delete path.
            #
            # token is deliberately not a foreign key. Cleaning up dead links
            # must not erase the record of what they did, and the trail is read
            # after the link row is gone.
            #
            # detail holds the small, non-sensitive facts of one event (the
            # decision, the reason codes, an execution outcome) -- never a
            # credential and never a payload the link itself did not expose.
            name="ghat_delegation_events",
            columns=(
                _SERIAL,
                # The uuid the link's URL carried; the join key.
                Column("token", ColumnType.VARCHAR, length=64, nullable=False),
                # issued | approved | denied | executed | completed | failed |
                # cancelled -- stable strings, written by the store.
                Column("event", ColumnType.VARCHAR, length=32, nullable=False),
                # When it happened, as the recording process observed it.
                Column("at", ColumnType.TIMESTAMPTZ, nullable=False),
                Column("actor", ColumnType.VARCHAR, length=255),
                Column("subject", ColumnType.VARCHAR, length=255),
                Column("detail", ColumnType.JSONB),
            ),
            indexes=(
                # One link's history, oldest first.
                Index("idx_delegation_events_token", ("token", "at")),
                # "What happened lately", across links.
                Index("idx_delegation_events_at", ("at",)),
            ),
        ),
        Table(
            # A HITL task: an agent asks a person to do exactly one thing, and
            # the person does it in their own session. The row carries no
            # grant: ``token`` is an unguessable uuid the URL carries, ``target``
            # is shown read-only, ``intent`` is the agent's reason, and the
            # terminal state is what the agent reads back.
            #
            # ``active_key`` duplicates ``target_key`` while the task is pending
            # and is NULL afterwards, so UNIQUE(subject, active_key) means "one
            # waiting task per subject per target" and lets finished rows keep
            # the same target. Postgres allows the many NULLs that leaves.
            #
            # ``expired`` is derived from ``expires_at`` and never stored; a
            # failed action is ``completed`` with outcome.status = failed, not a
            # state of its own.
            name="ghat_user_tasks",
            columns=(
                _SERIAL,
                # The uuid the task URL carries. Unique, never reused.
                Column("token", ColumnType.VARCHAR, length=64, nullable=False, unique=True),
                # The subject the task belongs to, as the issuing credential
                # resolved it (local user id, or the console's mapped subject).
                Column("subject", ColumnType.VARCHAR, length=255, nullable=False),
                # One of the task-enabled actions.
                Column("action_id", ColumnType.VARCHAR, length=64, nullable=False),
                # Read-only target fields the page shows (repository, alias, ...).
                Column("target", ColumnType.JSONB, nullable=False),
                # Normalised target: owner/name lower-cased, or the alias.
                Column("target_key", ColumnType.VARCHAR, length=255, nullable=False),
                # target_key while pending, NULL once terminal (see above).
                Column("active_key", ColumnType.VARCHAR, length=255),
                # The agent's stated reason: bounded, escaped, labelled unverified.
                Column("intent", ColumnType.VARCHAR, length=512),
                # pending | completed | declined. Expiry is derived.
                Column("state", ColumnType.VARCHAR, length=16, nullable=False, default="pending"),
                # executed | observed; NULL while pending.
                Column("source", ColumnType.VARCHAR, length=16),
                # outcome.status = succeeded | failed, plus error_code/message.
                Column("outcome", ColumnType.JSONB),
                _TIMESTAMP_CREATED,
                Column("expires_at", ColumnType.TIMESTAMPTZ, nullable=False),
                Column("completed_at", ColumnType.TIMESTAMPTZ),
                Column("completed_by", ColumnType.VARCHAR, length=255),
                Column("declined_at", ColumnType.TIMESTAMPTZ),
                Column("declined_by", ColumnType.VARCHAR, length=255),
            ),
            unique_constraints=(UniqueConstraint(("subject", "active_key")),),
            indexes=(
                # "What is waiting for me" and the inbox's state filter.
                Index("idx_user_tasks_subject_state", ("subject", "state")),
            ),
        ),
        Table(
            # Append-only trail of one task's life. No foreign key: cleaning up
            # old tasks must not erase what they did, and the trail is read
            # after the task row is gone. ``detail`` carries no secret.
            name="ghat_task_events",
            columns=(
                _SERIAL,
                Column("token", ColumnType.VARCHAR, length=64, nullable=False),
                # created | completed | declined
                Column("event", ColumnType.VARCHAR, length=32, nullable=False),
                Column("at", ColumnType.TIMESTAMPTZ, nullable=False),
                Column("actor", ColumnType.VARCHAR, length=255),
                Column("subject", ColumnType.VARCHAR, length=255),
                Column("detail", ColumnType.JSONB),
            ),
            indexes=(
                Index("idx_task_events_token", ("token", "at")),
                Index("idx_task_events_at", ("at",)),
            ),
        ),
    ),
)

#: The PAT provider's table. It lives here as data rather than in
#: ``credentials/pat`` so both renderers see one schema; the provider keeps its
#: own model and lifecycle.
PAT_SCHEMA = Table(
    name="ghat_pat_credentials",
    columns=(
        _SERIAL,
        # The owner, when the credential was registered by a person. NULL is
        # the deployment's own credential: registered by an operator command,
        # and only the unscoped path lists it.
        Column("user_id", ColumnType.INTEGER),
        # Operator-facing alias; the CLI's primary key.
        Column("name", ColumnType.VARCHAR, length=100, nullable=False, unique=True),
        # The PAT's own name on GitHub -- what the user typed when creating it.
        # GitHub never exposes it through the API, so it is registered by hand
        # and exists only to help a human tell two tokens apart.
        Column("github_name", ColumnType.VARCHAR, length=255),
        # The secret -- plaintext by design for a single-user self-hosted
        # deployment; see models/pat_credential.py for the trade-off.
        Column("token", ColumnType.TEXT, nullable=False, unique=True),
        Column("owner_login", ColumnType.VARCHAR, length=100),
        Column("scope", ColumnType.VARCHAR, length=100, default="repo,workflow"),
        Column("expires_at", ColumnType.TIMESTAMPTZ),
        Column("is_active", ColumnType.BOOLEAN, nullable=False, default=True),
        # Probe results, cached so gating a trigger needs no network round trip.
        Column("can_read_actions", ColumnType.BOOLEAN),
        Column("can_write_actions", ColumnType.BOOLEAN),
        Column("can_manage_webhooks", ColumnType.BOOLEAN),
        Column("capabilities_probed_at", ColumnType.TIMESTAMPTZ),
        _TIMESTAMP_CREATED,
        _TIMESTAMP_UPDATED,
    ),
    # SET NULL: dropping a user returns their credentials to the operator
    # rather than destroying them, and a credential with no owner is the
    # legacy state already. (Access rows in ghat_user_repositories cascade
    # instead -- access has no meaning without its user, a credential does.)
    foreign_keys=(ForeignKey("user_id", "ghat_users", on_delete=OnDelete.SET_NULL),),
    indexes=(
        Index("idx_pat_active", ("is_active",)),
        Index("idx_pat_user", ("user_id",)),
    ),
)

#: Per-repository probe results. A PAT's Actions permission is repository
#: scoped; the credential row's boolean only records the last probe, so a
#: trigger gate must ask "write on *this* repository", not "write somewhere".
CREDENTIAL_REPOSITORY_CAPABILITY_SCHEMA = Table(
    name="ghat_credential_repository_capabilities",
    columns=(
        _SERIAL,
        Column("credential_id", ColumnType.INTEGER, nullable=False),
        Column("repository_id", ColumnType.INTEGER, nullable=False),
        Column("can_read_actions", ColumnType.BOOLEAN),
        Column("can_write_actions", ColumnType.BOOLEAN),
        Column("can_manage_webhooks", ColumnType.BOOLEAN),
        Column("probed_at", ColumnType.TIMESTAMPTZ),
        _TIMESTAMP_CREATED,
        _TIMESTAMP_UPDATED,
    ),
    foreign_keys=(
        ForeignKey("credential_id", "ghat_pat_credentials", on_delete=OnDelete.CASCADE),
        ForeignKey("repository_id", "ghat_repositories", on_delete=OnDelete.CASCADE),
    ),
    unique_constraints=(UniqueConstraint(("credential_id", "repository_id")),),
    indexes=(Index("idx_capability_repository", ("repository_id",)),),
)

SCHEMA = Schema(
    tables=CORE_SCHEMA.tables,
    legacy_tables=CORE_SCHEMA.legacy_tables,
    provider_tables=(PAT_SCHEMA, CREDENTIAL_REPOSITORY_CAPABILITY_SCHEMA),
)


def provider_table(name: str) -> Table:
    """Return a provider-owned table definition by name.

    Args:
        name: Table name, for example ``ghat_pat_credentials``.

    Raises:
        KeyError: No provider table has that name.
    """
    for table in SCHEMA.provider_tables:
        if table.name == name:
            return table
    raise KeyError(f"no provider table named '{name}'")


__all__ = [
    "CORE_SCHEMA",
    "DefaultNow",
    "PAT_SCHEMA",
    "SCHEMA",
    "Column",
    "ColumnType",
    "ForeignKey",
    "Index",
    "OnDelete",
    "Schema",
    "Table",
    "UniqueConstraint",
    "provider_table",
]
