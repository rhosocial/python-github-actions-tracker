# src/rhosocial/github_actions_tracker/models/impl/postgres/schema.py
"""The schema as named expressions, built with the PostgreSQL backend's own DDL.

Every function here is a named expression: its first parameter is the
PostgreSQL ``dialect`` and it returns a typed DDL statement (a
``BaseExpression``) that renders itself through that dialect. No function
returns SQL text, and no caller assembles a statement from parts -- so the
definition of this schema is this module, and what a deploy applies is exactly
what a reviewer reads.

The statements are fetched by dotted name, which is the backend's own interface
for it::

    python -m rhosocial.activerecord.backend.impl.postgres named-expression \
        rhosocial.github_actions_tracker.models.impl.postgres.schema.create_table \
        --force --param table=ghat_users --param schema=ghat

``--force`` is required because a DDL statement is not a ``SELECT``; without it
the CLI refuses to execute, which is the safe default. ``--list`` over this
module shows every definition with its parameters, and ``--dry-run`` renders the
SQL without executing it.

**Why named queries and not model helpers.** The ActiveRecord line deliberately
has no cross-backend ``create_table`` / ``drop_table`` /
``create_table_statement`` conveniences: an application that creates tables
binds the *specific* backend's dialect and lets it render the statement. This
module is that binding for PostgreSQL, and :mod:`models.impl.postgres.migration` is the one
place that applies it.

**Nothing here decides when.** Applying these is deploy work (the container's
init scripts, CI, an operator). The running service issues no DDL except the
monthly partitions the write path needs, which cannot be decided at deploy time
-- see :mod:`models.impl.postgres.partitions`.

Types come from :mod:`models.impl.postgres.model`, which stays dialect-neutral data. The
translation from that data to statement nodes lives in :class:`PostgresSchema`.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from typing import TYPE_CHECKING, Any

from .model import SCHEMA, Column, ColumnType, DefaultNow, ForeignKey, Table, partition_name

if TYPE_CHECKING:
    from rhosocial.activerecord.backend.dialect import SQLDialectBase

#: The version the statements are rendered for. Only version-gated syntax reads
#: it (the identity clause and ``NULLS NOT DISTINCT``); every construct this
#: schema uses is available well below it.
POSTGRES_VERSION = (18, 0, 0)

#: The extensions a fresh database needs before its indexes can be created.
#: ``pg_trgm`` answers the substring search over log text; without it the GIN
#: index cannot be built at all, so this belongs to provisioning rather than to
#: a best-effort startup step.
EXTENSIONS: tuple[str, ...] = ("pg_trgm",)


class PostgresSchema:
    """Build this schema's statements on one PostgreSQL dialect.

    One instance is bound to the dialect that will render (and the schema that
    will hold the objects); every method then answers with a statement node. The
    methods are the vocabulary :mod:`models.impl.postgres.model` is expressed in -- if a new
    column needs a construct beyond it, the model gains a field and this class
    gains a method, which is what keeps "can the backend express the schema" a
    checkable question.
    """

    def __init__(self, dialect: SQLDialectBase, schema_name: str = "") -> None:
        """Bind the renderer.

        Args:
            dialect: The PostgreSQL dialect instance, usually ``backend.dialect``.
            schema_name: The schema objects live in. Empty means unqualified
                names, which is right for a ``public`` deployment and for the
                test suite; a named schema makes the statements independent of
                the connection's ``search_path``.
        """
        self._dialect = dialect
        self._schema_name = schema_name

    @property
    def schema_name(self) -> str:
        """The schema qualified names are placed in (empty means unqualified)."""
        return self._schema_name

    def table_node(self, name: str) -> Any:
        """The expression object naming a table, qualified when a schema is bound."""
        from rhosocial.activerecord.backend.expression.objects import Table as TableNode

        return TableNode(self._dialect, name, schema_name=self._schema_name or None)

    # ---- statements ---------------------------------------------------------

    def create_schema(self, name: str) -> Any:
        """``CREATE SCHEMA IF NOT EXISTS`` for the schema this deployment uses."""
        from rhosocial.activerecord.backend.expression.objects import Schema as SchemaNode
        from rhosocial.activerecord.backend.expression.statements.ddl_schema import (
            CreateSchemaStatement,
        )

        return CreateSchemaStatement(
            self._dialect,
            schema=SchemaNode(self._dialect, name),
            if_not_exists=True,
        )

    def enable_extension(self, name: str) -> Any:
        """``CREATE EXTENSION IF NOT EXISTS``, pinned to ``public``.

        Pinned rather than left to the caller: the application's tables live in
        their own schema, and an extension installed there is invisible to a
        connection whose ``search_path`` does not name it.
        """
        from rhosocial.activerecord.backend.impl.postgres.expression import (
            PostgresCreateExtensionStatement,
        )

        return PostgresCreateExtensionStatement(
            self._dialect,
            name=name,
            schema="public",
            if_not_exists=True,
        )

    def define_table(self, name: str) -> Any:
        """``CREATE TABLE IF NOT EXISTS`` for one table of :data:`SCHEMA`.

        Args:
            name: The table name, as :mod:`models.impl.postgres.model` declares it.

        Raises:
            KeyError: No table has that name; a typo must not silently apply
                nothing.
        """
        from rhosocial.activerecord.backend.expression.statements.ddl_table import (
            CreateTableStatement,
        )

        table = SCHEMA.table(name)
        partition_column = table.partition.column if table.partition is not None else None
        primary_key_columns: tuple[str, ...] = ()
        column_uniques: list[str] = []
        if partition_column is not None:
            primary_key_columns = tuple(
                column.name for column in table.columns if column.primary_key
            )
            column_uniques = [
                column.name for column in table.columns if column.unique and not column.primary_key
            ]

        return CreateTableStatement(
            self._dialect,
            table=self.table_node(table.name),
            if_not_exists=True,
            partition=(self.partition_clause(table) if table.partition is not None else None),
            columns=[
                self.column_definition(column, table_is_partitioned=partition_column is not None)
                for column in table.columns
            ],
            table_constraints=[
                *(
                    [self.primary_key_constraint(primary_key_columns, partition_column)]
                    if primary_key_columns
                    else []
                ),
                *(self.table_constraint(key) for key in table.foreign_keys),
                *(
                    self.unique_constraint(unique.columns, partition_column)
                    for unique in table.unique_constraints
                ),
                *(self.unique_constraint((name,), partition_column) for name in column_uniques),
            ],
        )

    def define_index(self, name: str) -> Any:
        """``CREATE INDEX IF NOT EXISTS`` for one index of :data:`SCHEMA`.

        The operator class and the access method are typed arguments here, not
        a hint: ``gin_trgm_ops`` over ``log_content`` is what lets a trigram
        index answer a substring match, and the renderer emits both.

        Raises:
            KeyError: No table declares an index of that name.
        """
        from rhosocial.activerecord.backend.expression.objects import Index as IndexNode
        from rhosocial.activerecord.backend.impl.postgres.expression import (
            PostgresCreateIndexExpression,
        )

        table, index = SCHEMA.index(name)
        return PostgresCreateIndexExpression(
            self._dialect,
            index=IndexNode(self._dialect, index.name),
            table=self.table_node(table.name),
            columns=list(index.columns),
            unique=index.unique,
            if_not_exists=True,
            index_type=index.method,
            opclasses=(dict.fromkeys(index.columns, index.opclass) if index.opclass else None),
            nulls_not_distinct=index.nulls_not_distinct,
        )

    def create_partition(self, table: str, bucket: date) -> Any:
        """``CREATE TABLE ... PARTITION OF`` for one table and one month.

        The bounds are month-aligned dates and the partition is named after the
        month (:func:`models.impl.postgres.model.partition_name`), so naming a month is the
        whole interface -- a caller cannot create a partition that disagrees with
        the name it will be found under.

        Raises:
            KeyError: The table is not partitioned.
        """
        from rhosocial.activerecord.backend.impl.postgres.expression.statements.ddl import (
            PostgresCreatePartitionStatement,
        )

        declared = SCHEMA.table(table)
        if declared.partition is None:
            raise KeyError(f"table '{table}' is not partitioned")

        start = bucket.replace(day=1)
        if start.month == 12:
            end_year, end_month = start.year + 1, 1
        else:
            end_year, end_month = start.year, start.month + 1
        return PostgresCreatePartitionStatement(
            self._dialect,
            partition_name=partition_name(declared.name, start),
            parent_table=declared.name,
            partition_type="RANGE",
            partition_values={
                "from": start.isoformat(),
                "to": date(end_year, end_month, 1).isoformat(),
            },
            schema=self._schema_name or None,
            parent_schema=self._schema_name or None,
            if_not_exists=True,
        )

    def drop_table(self, name: str) -> Any:
        """``DROP TABLE IF EXISTS ... CASCADE`` for one table.

        ``CASCADE`` on purpose: a teardown drops the dependants first
        (:meth:`models.impl.postgres.model.Schema.drop_order`), and a retired table this schema
        no longer declares still has to go without asking about its keys.
        """
        from rhosocial.activerecord.backend.expression.statements.ddl_table import (
            DropTableStatement,
        )

        return DropTableStatement(
            self._dialect,
            table=self.table_node(name),
            if_exists=True,
            cascade=True,
        )

    # ---- the vocabulary -----------------------------------------------------

    def data_type(self, column: Column, *, plain_integer_for_identity: bool = False) -> Any:
        """Build the expression-system type node for a column.

        ``plain_integer_for_identity`` keeps a surrogate key as a plain
        ``INTEGER`` when the ``GENERATED BY DEFAULT AS IDENTITY`` clause is going
        to spell out the auto-increment: ``SERIAL`` plus an identity clause would
        state the same fact twice, and the identity form is the one that carries
        the version gate.

        Raises:
            KeyError: The column type has no mapping; the schema and this class
                must be extended together.
        """
        from rhosocial.activerecord.backend.expression.types import (
            BigIntType,
            BooleanType,
            IntegerType,
            JsonBType,
            TextType,
            VarCharType,
        )
        from rhosocial.activerecord.backend.expression.types.datetime_ import (
            DateType,
            TimestampTzType,
        )
        from rhosocial.activerecord.backend.impl.postgres.expression.types import (
            PostgresSerialType,
        )

        d = self._dialect
        builders: dict[ColumnType, Callable[[], Any]] = {
            ColumnType.SERIAL: (
                (lambda: IntegerType(d))
                if plain_integer_for_identity
                else (lambda: PostgresSerialType(d))
            ),
            ColumnType.INTEGER: lambda: IntegerType(d),
            ColumnType.BIGINT: lambda: BigIntType(d),
            ColumnType.VARCHAR: lambda: VarCharType(d, column.length or 255),
            ColumnType.TEXT: lambda: TextType(d),
            ColumnType.BOOLEAN: lambda: BooleanType(d),
            ColumnType.TIMESTAMPTZ: lambda: TimestampTzType(d),
            ColumnType.JSONB: lambda: JsonBType(d),
            ColumnType.DATE: lambda: DateType(d),
        }
        return builders[column.type]()

    def default_value(self, column: Column) -> Any:
        """Turn a column's declared default into an expression node.

        The default reaches SQL through the expression system's own value
        channel: a Python value passed to ``ColumnDefaultConstraint`` is wrapped
        in an ``inline=True`` literal by ``DefaultValueClause``, which is what a
        DDL position requires (it accepts no bind parameters).

        ``DefaultNow`` is the one case that is a call rather than a value, so it
        becomes a ``FunctionCall``. Passing the text ``"NOW()"`` as a string
        would have rendered a quoted literal that silently stops being a
        timestamp.

        Raises:
            TypeError: The default is a type the expression system has no value
                node for.
        """
        from rhosocial.activerecord.backend.expression.functions import current_timestamp

        value = column.default
        if isinstance(value, DefaultNow):
            return current_timestamp(self._dialect)
        if isinstance(value, (bool, int, float, str)):
            # A plain value: ColumnDefaultConstraint wraps it as an inline literal.
            return value
        raise TypeError(
            f"column '{column.name}' has a default of type {type(value).__name__}, "
            "which the expression system has no node for"
        )

    def column_definition(self, column: Column, *, table_is_partitioned: bool = False) -> Any:
        """Build a ``ColumnDefinition`` with its constraints wrapped as productions.

        An auto-increment key is rendered as ``GENERATED BY DEFAULT AS IDENTITY``
        by the backend itself, from the column's own attributes -- so the type
        stays plain ``INTEGER`` rather than ``SERIAL``. Two spellings of one fact
        would be one too many, and the identity form is the one that also carries
        the version gate (PostgreSQL 9 refuses here instead of rendering a clause
        its server rejects).

        A column-level ``UNIQUE`` is *dropped* on a partitioned table and
        re-declared at table level with the partition column added: PostgreSQL
        rejects a unique key that does not contain the partition column, and a
        table-level constraint is the only place the two can be spelled together.
        """
        from rhosocial.activerecord.backend.expression.statements.ddl_table import (
            ColumnConstraint,
            ColumnDefaultConstraint,
            ColumnDefinition,
            ColumnNotNullConstraint,
            ColumnPrimaryKeyConstraint,
            ColumnUniqueConstraint,
            IdentityClause,
        )

        d = self._dialect
        constraints = []
        if column.primary_key and not table_is_partitioned:
            constraints.append(ColumnConstraint(d, branch=ColumnPrimaryKeyConstraint(d)))
        elif column.primary_key or not column.nullable:
            # The partition-keyed key moves to table level, but its column is
            # still not nullable: a primary key column is implicitly NOT NULL,
            # and the table-level declaration does not add it for the columns it
            # names.
            constraints.append(ColumnConstraint(d, branch=ColumnNotNullConstraint(d)))
        if column.unique and not table_is_partitioned:
            constraints.append(ColumnConstraint(d, branch=ColumnUniqueConstraint(d)))
        if column.default is not None:
            constraints.append(
                ColumnConstraint(d, branch=ColumnDefaultConstraint(d, self.default_value(column)))
            )
        identity: list[Any] = []
        if column.primary_key and column.type is ColumnType.SERIAL:
            # The primary-key constraint carries no auto-increment flag: the
            # backend answers that question with a *column suggestion*, whose
            # PostgreSQL answer is SERIAL. This schema wants the identity
            # spelling instead (plain INTEGER, server-generated, version-gated),
            # so it states the clause on the column's attributes channel.
            identity.append(IdentityClause(d, "BY DEFAULT"))

        return ColumnDefinition(
            d,
            column.name,
            self.data_type(column, plain_integer_for_identity=column.primary_key),
            attributes=identity or None,
            constraints=constraints or None,
        )

    def table_constraint(self, key: ForeignKey) -> Any:
        """Build a table-level ``FOREIGN KEY`` wrapped in its production node."""
        from rhosocial.activerecord.backend.expression.statements.ddl_table import (
            ReferentialAction,
            TableConstraint,
            TableForeignKeyConstraint,
        )

        d = self._dialect
        return TableConstraint(
            d,
            branch=TableForeignKeyConstraint(
                d,
                [key.column],
                (self.table_node(key.references_table), [key.references_column]),
                on_delete=(ReferentialAction(key.on_delete.value) if key.on_delete else None),
            ),
        )

    def unique_constraint(
        self, columns: tuple[str, ...], partition_column: str | None = None
    ) -> Any:
        """Build a table-level ``UNIQUE`` over one or more columns.

        On a partitioned table the partition column is appended, because
        PostgreSQL requires every unique and primary key to contain it: "one log
        per job" then reads ``UNIQUE (job_id, bucket)``, which is the *same* rule
        -- the bucket is a function of the row's own job, so two rows that would
        have collided collide just the same.
        """
        from rhosocial.activerecord.backend.expression.statements.ddl_table import (
            TableConstraint,
            TableUniqueConstraint,
        )

        d = self._dialect
        names = list(columns)
        if partition_column is not None and partition_column not in names:
            names.append(partition_column)
        return TableConstraint(d, branch=TableUniqueConstraint(d, names))

    def primary_key_constraint(
        self, columns: tuple[str, ...], partition_column: str | None = None
    ) -> Any:
        """Build a table-level ``PRIMARY KEY``, with the partition column appended.

        Same rule and same reasoning as :meth:`unique_constraint`: on a
        partitioned table a primary key without the partition column is refused
        by the server outright -- ``unique constraint on partitioned table must
        include all partitioning columns`` -- and the pair ``(id, bucket)`` is
        the same key ``(id)`` was, because the bucket is part of what identifies
        the row.
        """
        from rhosocial.activerecord.backend.expression.statements.ddl_table import (
            TableConstraint,
            TablePrimaryKeyConstraint,
        )

        d = self._dialect
        names = list(columns)
        if partition_column is not None and partition_column not in names:
            names.append(partition_column)
        return TableConstraint(d, branch=TablePrimaryKeyConstraint(d, names))

    def partition_clause(self, table: Table) -> Any:
        """Build the ``PARTITION BY RANGE`` clause, when the table is partitioned.

        The monthly bucket is a range over one date column -- ``bucket`` -- and
        the strategy enum is the expression system's: a clause the backend's own
        formatter renders, rather than a string this project maintains.
        """
        from rhosocial.activerecord.backend.expression import Column as ColumnNode
        from rhosocial.activerecord.backend.expression import PartitionClause
        from rhosocial.activerecord.backend.suggestion import PartitionStrategy

        d = self._dialect
        if table.partition is None:
            raise KeyError(f"table '{table.name}' is not partitioned")
        return PartitionClause(
            d,
            method=PartitionStrategy.RANGE,
            keys=[ColumnNode(d, table.partition.column)],
        )


# ---- named expressions ------------------------------------------------------
#
# The dotted names deploy and CI use. Each is a plain function whose first
# parameter is the dialect; the resolver injects it, so the parameters a caller
# supplies are the ones ``--list`` prints. Required parameters come first so a
# missing one is a resolver error rather than a statement about table ''.


def create_schema(dialect: SQLDialectBase, name: str = "ghat") -> Any:
    """Create the schema the deployment's tables live in.

    ``IF NOT EXISTS`` makes it idempotent: provisioning runs on every boot and on
    every ``db init``, and a schema that already exists answers in microseconds.

    Args:
        name: The schema identifier. Passing ``public`` is harmless -- the
            statement is a no-op -- so a deployment can pass its configured name
            without special-casing.
    """
    return PostgresSchema(dialect).create_schema(name)


def enable_extension(dialect: SQLDialectBase, name: str = "pg_trgm") -> Any:
    """Enable an extension, pinned to ``public``.

    Args:
        name: One of :data:`EXTENSIONS`.
    """
    return PostgresSchema(dialect).enable_extension(name)


def create_table(dialect: SQLDialectBase, table: str, schema: str = "") -> Any:
    """Create one table of the schema.

    Args:
        table: The table name; ``SCHEMA.table_names()`` is the set.
        schema: The schema to qualify the table with; empty means unqualified
            (the connection's ``search_path`` decides).
    """
    return PostgresSchema(dialect, schema).define_table(table)


def create_index(dialect: SQLDialectBase, index: str, schema: str = "") -> Any:
    """Create one index of the schema, with its access method and operator class.

    Args:
        index: The index name; ``SCHEMA.index_names()`` is the set.
        schema: The schema to qualify the table with; empty means unqualified.
    """
    return PostgresSchema(dialect, schema).define_index(index)


def create_partition(
    dialect: SQLDialectBase,
    table: str,
    year: str,
    month: str,
    schema: str = "",
) -> Any:
    """Create one monthly partition of a partitioned table.

    The CLI passes parameters as text, so ``year`` and ``month`` are parsed here
    rather than in the deploy script: a bad month is an error at the boundary,
    not a partition whose name nothing will ever find.

    Args:
        table: A partitioned table; ``SCHEMA.partitioned_tables()`` is the set.
        year: Four digits, e.g. ``2026``.
        month: ``1`` to ``12``.
        schema: The schema to qualify the partition and its parent with.

    Raises:
        ValueError: The month is not a real month.
    """
    bucket = date(int(year), int(month), 1)
    return PostgresSchema(dialect, schema).create_partition(table, bucket)


def drop_table(dialect: SQLDialectBase, table: str, schema: str = "") -> Any:
    """Drop one table (``IF EXISTS ... CASCADE``), for a reset.

    Args:
        table: The table name. Retired names (``SCHEMA.legacy_tables``) are
            accepted too: a reset leaves no orphans behind, and those tables
            have no declaration left to be looked up in.
        schema: The schema to qualify the table with; empty means unqualified.
    """
    return PostgresSchema(dialect, schema).drop_table(table)


__all__ = [
    "EXTENSIONS",
    "POSTGRES_VERSION",
    "PostgresSchema",
    "create_index",
    "create_partition",
    "create_schema",
    "create_table",
    "drop_table",
    "enable_extension",
]
