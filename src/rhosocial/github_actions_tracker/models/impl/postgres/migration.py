# src/rhosocial/github_actions_tracker/models/impl/postgres/migration.py
"""The schema's migration, ordered -- the one place DDL is applied.

The definitions live in :mod:`models.impl.postgres.schema`; this module decides
**which of them, in what order, with what parameters** and either executes them
or renders the backend-CLI commands a deploy runs instead. Two properties follow
from that split, and both are the point of it:

* the schema has **one** definition. A statement applied by the container's init
  script, by CI, by ``db init`` and by the test fixture is the same statement,
  because all four resolve the same dotted names through the same resolver;
* the running service issues no DDL. Applying it is deploy work: the boot path
  only asks whether the tables exist (:func:`models.impl.postgres.missing_tables`),
  and the one exception -- the monthly partitions the write path needs -- is
  documented in :mod:`models.impl.postgres.partitions`, because a month a backfill
  writes into cannot be known at deploy time.

Order is written down rather than inferred: a schema diff is easier to review
when the sequence is explicit, and a foreign key only exists once its parent
table does. Tables come from :data:`models.impl.postgres.model.SCHEMA`'s own
creation order, then their indexes (a partitioned parent must exist before an
index can be declared on it), then the current and next month's partitions -- the
state ``db init`` has always left behind, so a first capture cannot fail on a
missing partition.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any

from rhosocial.activerecord.backend.named_expression import resolve_named_expression

from . import schema
from .identity import IdentityTables
from .model import SCHEMA

#: The module every definition is resolved from; ``<MODULE>.<function>`` is the
#: dotted name the backend CLI takes.
MODULE = schema.__name__

#: The backend CLI that applies a named expression. ``--force`` is part of the
#: contract, not a convenience: the CLI refuses a non-``SELECT`` statement
#: without it.
BACKEND_CLI = "python -m rhosocial.activerecord.backend.impl.postgres"

#: How many months of the log partitions provisioning prepares. ``1`` means "this
#: month and the next", the same span ``db init`` has always created: a run that
#: finishes just after midnight rolls into a month this boot did not prepare.
MONTHS_AHEAD = 1


@dataclass(frozen=True)
class NamedStatement:
    """One named expression, with the parameters it is called with."""

    name: str
    params: Mapping[str, Any] = field(default_factory=dict)
    #: The module the definition lives in. This service's own queries are the
    #: default; the optional identity tables come from the library's module,
    #: which is the same resolver path a deploy already executes.
    module: str = MODULE

    @classmethod
    def from_dotted(cls, dotted: str, params: Mapping[str, Any]) -> NamedStatement:
        """Build a statement from the ``<module>.<function>`` name a resolver takes."""
        module, _, name = dotted.rpartition(".")
        if not module or not name:
            raise ValueError(f"not a dotted named expression: {dotted!r}")
        return cls(name=name, params=params, module=module)

    @property
    def qualified_name(self) -> str:
        """The dotted name a resolver and the backend CLI both take."""
        return f"{self.module}.{self.name}"

    def command(self) -> str:
        """The backend-CLI invocation that applies this statement.

        Rendered rather than executed: a deploy runs these, and printing them is
        the documented way to see what a deploy will do (``db schema --commands``).
        Connection arguments are deliberately absent -- the backend CLI reads them
        from ``POSTGRES_*``, which the deploy script maps from its own settings.
        """
        parts = [BACKEND_CLI, "named-expression", self.qualified_name, "--force"]
        for key, value in self.params.items():
            parts.extend(["--param", f"{key}={value}"])
        return " ".join(parts)


class Provisioning:
    """The schema's statement plan, bound to one PostgreSQL dialect.

    The object answers "what would a deploy apply" (:meth:`create_plan`,
    :meth:`commands`, :meth:`statements`) and "apply it" (:meth:`apply`,
    :meth:`create_all`, :meth:`drop_all`, :meth:`reset`). Execution goes through
    the resolver, so the statement executed is the statement a CLI invocation
    would execute -- there is no second rendering to drift from it.
    """

    def __init__(
        self, dialect: Any, schema_name: str = "", *, months_ahead: int = MONTHS_AHEAD
    ) -> None:
        """Bind the plan to a dialect and a schema.

        Args:
            dialect: The PostgreSQL dialect, usually ``backend.dialect``. A
                standalone ``PostgresDialect`` renders without a connection,
                which is what ``db schema --commands`` does.
            schema_name: The schema to create and to place objects in. Empty
                means unqualified names and no ``CREATE SCHEMA`` -- right for
                ``public`` and for the test suite.
            months_ahead: How many months of log partitions to prepare, on top of
                the current one.
        """
        self._dialect = dialect
        self._schema_name = schema_name
        self._months_ahead = months_ahead

    @property
    def schema_name(self) -> str:
        """The schema objects are placed in (empty means unqualified)."""
        return self._schema_name

    # ---- the plan -----------------------------------------------------------

    def _schema_param(self) -> dict[str, str]:
        return {"schema": self._schema_name} if self._schema_name else {}

    def create_plan(self) -> tuple[NamedStatement, ...]:
        """Every statement a fresh schema needs, in application order.

        Schema first (qualified DDL needs it to exist), then the extensions the
        indexes depend on, then tables, then indexes, then the partitions of the
        log tables. Indexes come after all tables because a partitioned parent's
        index is declared on the parent and carried down to its partitions.
        """
        plan: list[NamedStatement] = []
        if self._schema_name:
            plan.append(NamedStatement("create_schema", {"name": self._schema_name}))
        plan.extend(
            NamedStatement("enable_extension", {"name": name}) for name in schema.EXTENSIONS
        )
        plan.extend(
            NamedStatement("create_table", {"table": name, **self._schema_param()})
            for name in SCHEMA.table_names()
        )
        # The standalone identity's tables come from the library's named
        # queries, qualified with the same schema -- foreign keys included. On
        # an installation without the library there are none, which is the
        # honest answer: that deployment runs no local login.
        plan.extend(
            NamedStatement.from_dotted(dotted, params)
            for dotted, params in IdentityTables.create_steps(self._dialect, self._schema_name)
        )
        plan.extend(
            NamedStatement("create_index", {"index": name, **self._schema_param()})
            for name in SCHEMA.index_names()
        )
        plan.extend(
            NamedStatement(
                "create_partition",
                {
                    "table": table,
                    "year": str(bucket.year),
                    "month": str(bucket.month),
                    **self._schema_param(),
                },
            )
            for table in SCHEMA.partitioned_tables()
            for bucket in self._partitions()
        )
        return tuple(plan)

    def drop_plan(self) -> tuple[NamedStatement, ...]:
        """``DROP TABLE`` for every table, dependants first, retired names included."""
        return tuple(
            NamedStatement.from_dotted(dotted, params)
            for dotted, params in IdentityTables.drop_steps(self._schema_name)
        ) + tuple(
            NamedStatement("drop_table", {"table": name, **self._schema_param()})
            for name in (*SCHEMA.drop_order(), *SCHEMA.legacy_tables)
        )

    def _partitions(self) -> tuple[date, ...]:
        """This month and the next ``months_ahead`` months, as month starts."""
        current = datetime.now(timezone.utc).date().replace(day=1)
        buckets = [current]
        year, month = current.year, current.month
        for _ in range(self._months_ahead):
            year, month = (year + 1, 1) if month == 12 else (year, month + 1)
            buckets.append(date(year, month, 1))
        return tuple(buckets)

    # ---- what a deploy sees without a connection ---------------------------

    def commands(self) -> tuple[str, ...]:
        """The backend-CLI invocations, in order, for a deploy to run.

        Each line is self-contained except for the connection: the CLI reads
        ``POSTGRES_HOST`` / ``PORT`` / ``DATABASE`` / ``USER`` / ``PASSWORD`` from
        the environment.
        """
        return tuple(statement.command() for statement in self.create_plan())

    def statements(self) -> tuple[tuple[str, tuple[Any, ...]], ...]:
        """The rendered ``(sql, params)`` of every statement, without executing.

        A review aid and a test surface: the SQL comes from the same expression
        nodes the deploy executes, so reading it is reading the deployed shape.

        Raises:
            ValueError: A statement rendered bind parameters. A DDL position
                accepts none; parameters would mean something was rendered as a
                value that should have been inline.
        """
        rendered = []
        for statement in self.create_plan():
            sql, params = self._expression(statement).to_sql()
            if params:
                raise ValueError(
                    f"{statement.qualified_name} produced bind parameters {params!r}; "
                    "a schema statement must render inline"
                )
            rendered.append((sql, tuple(params)))
        return tuple(rendered)

    def _expression(self, statement: NamedStatement) -> Any:
        return resolve_named_expression(
            statement.qualified_name, self._dialect, dict(statement.params)
        )

    # ---- applying -----------------------------------------------------------

    async def apply(self, backend: Any, plan: tuple[NamedStatement, ...]) -> tuple[str, ...]:
        """Execute every statement of ``plan`` on ``backend``; return their SQL.

        Statements are applied one at a time so a failure points at one
        statement, and they carry no bind parameters -- a DDL position accepts
        none.

        Raises:
            ValueError: A statement rendered bind parameters.
        """
        executed: list[str] = []
        for statement in plan:
            sql, params = self._expression(statement).to_sql()
            if params:
                raise ValueError(
                    f"{statement.qualified_name} produced bind parameters {params!r}; "
                    "a schema statement must render inline"
                )
            await backend.execute(sql)
            executed.append(sql)
        return tuple(executed)

    async def create_all(self, backend: Any) -> tuple[str, ...]:
        """Create the schema, extensions, tables, indexes and this month's partitions."""
        return await self.apply(backend, self.create_plan())

    async def drop_all(self, backend: Any) -> tuple[str, ...]:
        """Drop every table of the schema, dependants first."""
        return await self.apply(backend, self.drop_plan())

    async def reset(self, backend: Any) -> tuple[str, ...]:
        """Drop and recreate the whole schema.

        This project keeps no migrations: a schema change is applied by
        rebuilding the database, which is what ``db reset`` does.
        """
        executed = list(await self.drop_all(backend))
        executed.extend(await self.create_all(backend))
        return tuple(executed)


__all__ = [
    "BACKEND_CLI",
    "MODULE",
    "MONTHS_AHEAD",
    "NamedStatement",
    "Provisioning",
]
