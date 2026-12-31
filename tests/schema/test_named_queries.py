# tests/schema/test_named_queries.py
"""The schema is defined once, as named queries, and they express all of it.

This test turns "the PostgreSQL dialect can express this schema" from a claim
into a check. It reads :mod:`models.impl.postgres.model`, resolves the *named* statements a
deploy applies -- the same dotted names the backend CLI takes -- and asserts that
each construct the model declares reaches SQL.

What is asserted is the definition deploy applies, not a parallel text: the
statements come from ``resolve_named_expression``, which is what the CLI calls,
and from :class:`models.impl.postgres.migration.Provisioning`, which is what ``db init``
calls. If a construct the model declares cannot be rendered, the resolver raises
and that is what fails here.
"""

from __future__ import annotations

import re

import pytest
from rhosocial.activerecord.backend.expression.objects import Table as TableNode
from rhosocial.activerecord.backend.expression.statements.ddl_table import (
    CreateTableStatement,
)
from rhosocial.activerecord.backend.impl.postgres.dialect import PostgresDialect
from rhosocial.activerecord.backend.named_expression import resolve_named_expression

from rhosocial.github_actions_tracker.models.impl.postgres import schema
from rhosocial.github_actions_tracker.models.impl.postgres.identity import IdentityTables
from rhosocial.github_actions_tracker.models.impl.postgres.migration import (
    MODULE,
    MONTHS_AHEAD,
    Provisioning,
)
from rhosocial.github_actions_tracker.models.impl.postgres.model import (
    SCHEMA,
    ColumnType,
    OnDelete,
)

#: The optional identity tables, appended to the plan when the library exists.
#: They are the library's declaration, not this schema's, so the tracker tests
#: filter them out of the assertions that are about :data:`SCHEMA`.
IDENTITY_TABLES = IdentityTables.table_names()
LIBRARY_MODULE = IdentityTables.QUERIES

#: The dialect the statements are rendered for. A standalone one, as the CLI's
#: ``--list`` mode builds: rendering needs no connection.
DIALECT = PostgresDialect(schema.POSTGRES_VERSION)

#: Every table this schema defines, core and provider alike, in creation order:
#: ``ghat_users`` first because two tables carry a ``user_id`` foreign key to it.
EXPECTED_TABLES = (
    "ghat_users",
    "ghat_user_tombstones",
    "ghat_repositories",
    "ghat_user_repositories",
    "ghat_repository_bindings",
    "ghat_repo_webhook_secrets",
    "ghat_workflows",
    "ghat_workflow_runs",
    "ghat_run_attempts",
    "ghat_jobs",
    "ghat_steps",
    "ghat_step_logs",
    "ghat_job_logs",
    "ghat_webhook_delivery",
    "ghat_capture_jobs",
    "ghat_user_tasks",
    "ghat_task_events",
    "ghat_pat_credentials",
    "ghat_credential_repository_capabilities",
)


def _rendered(schema_name: str = "") -> list[str]:
    """Return the statements provisioning applies, in order."""
    return [sql for sql, _params in Provisioning(DIALECT, schema_name).statements()]


def _created_tables(statements: list[str]) -> list[str]:
    """Extract table names from plain ``CREATE TABLE`` statements, in order."""
    names = []
    for statement in statements:
        match = re.match(r'CREATE TABLE IF NOT EXISTS "?([\w]+)"? \(', statement)
        if match:
            names.append(match.group(1))
    return names


def _created_indexes(statements: list[str]) -> list[tuple[str, str]]:
    """Extract ``(index name, table name)`` from ``CREATE INDEX`` statements."""
    found = []
    for statement in statements:
        match = re.match(
            r'CREATE (?:UNIQUE )?INDEX IF NOT EXISTS "?([\w]+)"? ON "?([\w]+)"?',
            statement,
        )
        if match:
            found.append((match.group(1), match.group(2)))
    return found


def test_the_definition_creates_every_table() -> None:
    """This schema's tables first, then the optional identity tables."""
    assert _created_tables(_rendered()) == [*EXPECTED_TABLES, *IDENTITY_TABLES]


def test_every_index_is_created_with_its_typed_options() -> None:
    """A declared index that does not render is an index nobody creates.

    Every index is rendered now, the operator-class one included: the head's
    ``PostgresCreateIndexExpression`` takes ``opclasses`` and the access method
    as typed arguments, so ``gin_trgm_ops`` no longer needs a statement written
    by hand beside the definition. Indexes the optional library declares are
    checked by its own suite; this test is about :data:`SCHEMA`.
    """
    expected = {
        (index.name, table.name) for table in SCHEMA.all_tables() for index in table.indexes
    }
    created = {found for found in _created_indexes(_rendered()) if found[1] not in IDENTITY_TABLES}
    assert created == expected

    trgm = [sql for sql in _rendered() if "idx_job_logs_trgm" in sql]
    assert len(trgm) == 1
    assert 'USING gin ("log_content" gin_trgm_ops)' in trgm[0]


def test_rendering_never_binds_parameters() -> None:
    rendered = "\n".join(_rendered())
    # A DDL statement must render inline; a bind parameter would mean something
    # was rendered as a value that should have been a literal.
    assert "%s" not in rendered
    assert "$1" not in rendered


def test_rendering_keeps_function_defaults_inline() -> None:
    """``DEFAULT CURRENT_TIMESTAMP`` stays a call, not a quoted string."""
    rendered = "\n".join(_rendered())
    assert 'created_at" TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP' in rendered
    assert "'NOW()'" not in rendered


def test_rendering_keeps_cascade_actions() -> None:
    rendered = "\n".join(_rendered())
    for table in SCHEMA.all_tables():
        for key in table.foreign_keys:
            if key.on_delete is OnDelete.CASCADE:
                assert f'REFERENCES "{key.references_table}"' in rendered
    assert "ON DELETE CASCADE" in rendered


@pytest.mark.parametrize(
    ("column_type", "expected"),
    [
        (ColumnType.SERIAL, "SERIAL"),
        (ColumnType.INTEGER, "INTEGER"),
        (ColumnType.BIGINT, "BIGINT"),
        (ColumnType.TEXT, "TEXT"),
        (ColumnType.BOOLEAN, "BOOLEAN"),
        # The expression system spells the timestamp its own way; the check is
        # that the type renders, not that it uses the model's shorthand.
        (ColumnType.TIMESTAMPTZ, "TIMESTAMP WITH TIME ZONE"),
        (ColumnType.JSONB, "JSONB"),
        (ColumnType.DATE, "DATE"),
    ],
)
def test_every_column_type_renders(column_type: ColumnType, expected: str) -> None:
    """Each type the model can declare is expressible by the vocabulary.

    A type that exists in the model but not in the renderer would only surface
    when a migration-free rebuild hit it in production.
    """
    from rhosocial.github_actions_tracker.models.impl.postgres.model import Column

    column = Column("probe", column_type, nullable=False)
    builder = schema.PostgresSchema(DIALECT)

    # The vocabulary builds the type node; a missing mapping raises here.
    node = builder.data_type(column)
    assert node is not None

    statement = CreateTableStatement(
        DIALECT,
        table=TableNode(DIALECT, "t"),
        columns=[
            builder.column_definition(
                Column("id", ColumnType.SERIAL, primary_key=True, nullable=False)
            ),
            builder.column_definition(column),
        ],
    )
    sql, _params = statement.to_sql()
    assert expected in sql


def test_varchar_length_is_honoured() -> None:
    from rhosocial.github_actions_tracker.models.impl.postgres.model import Column

    builder = schema.PostgresSchema(DIALECT)
    statement = CreateTableStatement(
        DIALECT,
        table=TableNode(DIALECT, "t"),
        columns=[
            builder.column_definition(
                Column("id", ColumnType.SERIAL, primary_key=True, nullable=False)
            ),
            builder.column_definition(Column("probe", ColumnType.VARCHAR, length=42)),
        ],
    )
    sql, _params = statement.to_sql()
    assert "VARCHAR(42)" in sql


# ---------------------------------------------------------------------------
# Partitioning
# ---------------------------------------------------------------------------


def _statement_for(table_name: str) -> str:
    return schema.create_table(DIALECT, table_name).to_sql()[0]


def test_the_log_tables_are_partitioned_by_their_execution_time() -> None:
    """The two log tables render as partitioned parents, by month.

    ``PARTITION BY RANGE`` is not decoration: without it a month cannot be
    dropped as a unit, and the whole point of the trigger-time column is that it
    becomes one. The key is the raw timestamp -- a ``date_trunc`` expression is
    not ``IMMUTABLE`` (the server refuses it), and a stored month would be a copy
    that can disagree with the value it was derived from.
    """
    for name in ("ghat_step_logs", "ghat_job_logs"):
        assert _statement_for(name).endswith('PARTITION BY RANGE ("attempt_created_at")'), name


def test_no_other_table_is_partitioned() -> None:
    """Partitioning the delivery ledger too would buy nothing: it is queried by
    time, dropped by age, and small."""
    for name in EXPECTED_TABLES:
        if name not in ("ghat_step_logs", "ghat_job_logs"):
            assert "PARTITION BY" not in _statement_for(name), name


def test_a_partitioned_table_carries_the_key_in_its_uniques() -> None:
    """PostgreSQL requires the partition column in every unique key.

    What must survive is the 1:1 rule: ``UNIQUE (step_id)`` became
    ``UNIQUE (step_id, attempt_created_at)``, and that timestamp is a function of
    the row's own parent -- so two rows that would have collided still collide.
    """
    step_logs = _statement_for("ghat_step_logs")
    assert 'UNIQUE ("step_id", "attempt_created_at")' in step_logs
    # The single-column form is what PostgreSQL rejects on a partitioned table.
    assert 'UNIQUE ("step_id")' not in step_logs

    job_logs = _statement_for("ghat_job_logs")
    assert 'UNIQUE ("job_id", "attempt_created_at")' in job_logs


def test_the_partition_column_renders_as_a_timestamp_on_both_log_tables() -> None:
    """A timestamp, not a date: the month is read off it, and the value is
    copied from ``ghat_run_attempts.github_created_at`` verbatim -- casting it to
    a date would lose the instant and make the copy lossy."""
    for name in ("ghat_step_logs", "ghat_job_logs"):
        assert '"attempt_created_at" TIMESTAMP WITH TIME ZONE' in _statement_for(name), name


def test_workflow_keys_carry_both_lookup_halves() -> None:
    """The by-path lookup is a key too, not a hint.

    ``RunController.store_workflow`` resolves a workflow by GitHub id when the
    payload carries one and by ``(repository_id, path)`` when it does not. The
    declaration here *is* the guarantee, for the concurrent insert in particular:
    two deliveries racing on the same path both insert while nothing constrains
    them, and ``find_one_or_create``'s recovery has no violation to recover from.
    """
    workflows = _statement_for("ghat_workflows")
    assert 'UNIQUE ("repository_id", "workflow_id")' in workflows
    assert 'UNIQUE ("repository_id", "path")' in workflows


def test_repository_access_is_a_join_table_not_an_owner_column() -> None:
    """A repository is global; who may use it is a relation, not a column."""
    repositories = _statement_for("ghat_repositories")
    assert '"user_id"' not in repositories

    access = _statement_for("ghat_user_repositories")
    assert 'UNIQUE ("user_id", "repository_id")' in access
    assert 'REFERENCES "ghat_users"' in access
    assert 'REFERENCES "ghat_repositories"' in access
    assert '"registered_at" TIMESTAMP WITH TIME ZONE NOT NULL' in access


def test_the_capture_queue_target_key_treats_a_null_job_as_one_value() -> None:
    """A run-level row has no job id, and PostgreSQL's default would let it repeat."""
    statements = [item for item in _rendered() if "uq_capture_jobs_target" in item]
    assert len(statements) == 1
    assert '"job_id"' in statements[0]
    assert "NULLS NOT DISTINCT" in statements[0]


# ---------------------------------------------------------------------------
# The named-query contract
# ---------------------------------------------------------------------------


def test_each_named_query_resolves_by_dotted_name() -> None:
    """Every statement a deploy applies is addressable by the CLI's dotted name.

    This is the contract the deploy depends on: a name that only the resolver's
    Python API knows would not be runnable from a shell, and a name that no
    longer resolves would fail at deploy time rather than here.
    """
    plan = Provisioning(DIALECT, "ghat").create_plan()
    assert all(statement.module in (MODULE, LIBRARY_MODULE) for statement in plan)
    for statement in plan:
        expression = resolve_named_expression(
            statement.qualified_name, DIALECT, dict(statement.params)
        )
        assert hasattr(expression, "to_sql")

    # The plan does not call every definition (a drop is not part of creation),
    # so the remaining names are resolved directly.
    drop = resolve_named_expression(f"{MODULE}.drop_table", DIALECT, {"table": "ghat_users"})
    assert hasattr(drop, "to_sql")


def test_the_plan_applies_schema_extension_tables_indexes_then_partitions() -> None:
    """Order is a deploy contract, not a preference: a key needs its parent table."""
    plan = Provisioning(DIALECT, "ghat").create_plan()
    assert plan[0].name == "create_schema"
    assert plan[1].name == "enable_extension"
    table_calls = [statement for statement in plan if statement.name == "create_table"]
    index_calls = [statement for statement in plan if statement.name == "create_index"]
    partition_calls = [statement for statement in plan if statement.name == "create_partition"]
    assert [statement.params["table"] for statement in table_calls] == [
        *EXPECTED_TABLES,
        *IDENTITY_TABLES,
    ]
    # This schema's tables and indexes are one block: the identity tables (and
    # their indexes) come after the tracker's tables and before its indexes.
    tracker_indexes = [
        plan.index(statement) for statement in index_calls if statement.module == MODULE
    ]
    identity_steps = [
        plan.index(statement) for statement in plan if statement.module == LIBRARY_MODULE
    ]
    if identity_steps:
        # The optional identity library is not installed in every CI job; when
        # it is, its tables (and indexes) sit between the tracker's tables and
        # its indexes.
        assert max(identity_steps) < min(tracker_indexes)
    last_table = max(plan.index(statement) for statement in table_calls)
    last_index = max(plan.index(statement) for statement in index_calls)
    first_partition = min(plan.index(statement) for statement in partition_calls)
    assert last_table < last_index
    assert last_index < first_partition
    # This month and the next, for each of the two log tables.
    assert len(partition_calls) == 2 * (1 + MONTHS_AHEAD)


def test_a_command_is_the_backend_cli_invocation() -> None:
    """What a deploy runs is printed, not improvised."""
    commands = Provisioning(DIALECT, "ghat").commands()
    assert commands[0].startswith(
        "python -m rhosocial.activerecord.backend.impl.postgres named-expression "
        f"{MODULE}.create_schema --force"
    )
    assert all("--force" in command for command in commands)
    assert all(MODULE in command or LIBRARY_MODULE in command for command in commands)


def test_the_trgm_extension_is_enabled_before_its_index() -> None:
    """Without ``pg_trgm`` the GIN index cannot be built at all."""
    plan = Provisioning(DIALECT, "ghat").create_plan()
    extension = next(statement for statement in plan if statement.name == "enable_extension")
    index = next(
        statement
        for statement in plan
        if statement.name == "create_index" and statement.params["index"] == "idx_job_logs_trgm"
    )
    assert extension.params["name"] == "pg_trgm"
    assert plan.index(extension) < plan.index(index)


def test_a_schema_name_qualifies_every_object() -> None:
    """Without a schema in the statements, a deploy's search_path decides."""
    rendered = "\n".join(_rendered("ghat"))
    assert 'CREATE TABLE IF NOT EXISTS "ghat"."ghat_users"' in rendered
    assert 'CREATE INDEX IF NOT EXISTS "idx_runs_commit" ON "ghat"."ghat_workflow_runs"' in rendered
    assert 'PARTITION OF "ghat"."ghat_step_logs"' in rendered


def test_an_unknown_table_is_an_error_not_an_empty_statement() -> None:
    with pytest.raises(KeyError):
        schema.create_table(DIALECT, "ghat_nonexistent")


def test_a_bad_month_is_an_error_at_the_boundary() -> None:
    """The CLI passes text; a month that is not a month must not name a partition."""
    with pytest.raises(ValueError):
        schema.create_partition(DIALECT, "ghat_step_logs", "2026", "13")


def test_drop_order_covers_every_table_and_legacy_name() -> None:
    """A reset must drop everything, including names this schema retired."""
    dropped = " ".join(
        resolve_named_expression(
            statement.qualified_name, DIALECT, dict(statement.params)
        ).to_sql()[0]
        for statement in Provisioning(DIALECT, "").drop_plan()
    )
    for name in EXPECTED_TABLES:
        assert f'"{name}"' in dropped
    assert '"ghat_github_tokens"' in dropped


def test_drops_the_parent_not_each_partition() -> None:
    """One drop per table: a partitioned parent takes its partitions with it, so
    teardown never has to know the table became a partition set."""
    plan = Provisioning(DIALECT, "").drop_plan()
    assert len(plan) == len(EXPECTED_TABLES) + len(SCHEMA.legacy_tables) + len(IDENTITY_TABLES)
    rendered = [
        resolve_named_expression(
            statement.qualified_name, DIALECT, dict(statement.params)
        ).to_sql()[0]
        for statement in plan
    ]
    assert not any("_2026_" in statement for statement in rendered)
