# tests/schema/test_ddl_renderers.py
"""The schema has one definition and one rendering; it must express the whole
definition.

This test turns "the Postgres expression system can express this schema" from a
claim into a check. It reads :mod:`schema.model`; if a construct the model
declares cannot be rendered, the renderer raises or produces something that is
not that construct, and that is what fails here.

The plain-SQL renderer that used to be compared against this one was deleted
with partitioning: it could not express ``PARTITION BY``, so the two renderings
could not always agree, and two answers to "what is this schema" is worse than
one. What is asserted now is that the executed rendering *contains* each
construct the model declares.
"""

from __future__ import annotations

import re

import pytest

from rhosocial.github_actions_tracker.schema import ddl_postgres
from rhosocial.github_actions_tracker.schema.model import (
    SCHEMA,
    ColumnType,
    OnDelete,
    Table,
)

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
    "ghat_delegated_links",
    "ghat_delegated_link_uses",
    "ghat_delegation_events",
    "ghat_pat_credentials",
)


def _rendered() -> list[str]:
    """Return the statements the service executes, in schema order."""
    return ddl_postgres.render_schema(SCHEMA)


def _created_tables(statements: list[str]) -> list[str]:
    """Extract table names from ``CREATE TABLE`` statements, in order."""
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


def test_the_renderer_creates_every_table() -> None:
    assert _created_tables(_rendered()) == list(EXPECTED_TABLES)


def test_every_index_is_created() -> None:
    """A declared index that does not render is an index nobody creates.

    A GIN index is the one exception, and the exception is the point: the
    expression system renders plain column names, so an operator-class index
    (``gin_trgm_ops``) is created by ``schema.ensure_accelerator_indexes`` as an
    explicit statement instead. Asserting that split here keeps the two from
    drifting -- an index that stops being rendered *and* is not in the accelerator
    list fails this test.
    """
    from rhosocial.github_actions_tracker.schema import _TRGM_INDEXES

    operator_class = {
        (index.name, table.name)
        for table in SCHEMA.all_tables()
        for index in table.indexes
        if index.method == "gin" or index.opclass
    }
    expected = {
        (index.name, table.name) for table in SCHEMA.all_tables() for index in table.indexes
    } - operator_class
    assert set(_created_indexes(_rendered())) == expected
    assert operator_class == {(name, table) for table, _column, name in _TRGM_INDEXES}


def test_expression_rendering_never_binds_parameters() -> None:
    rendered = "\n".join(_rendered())
    # A DDL statement must render inline; a bind parameter would mean something
    # was rendered as a value that should have been a literal.
    assert "%s" not in rendered
    assert "$1" not in rendered


def test_expression_rendering_keeps_function_defaults_inline() -> None:
    """``DEFAULT CURRENT_TIMESTAMP`` stays a call, not a quoted string."""
    rendered = "\n".join(_rendered())
    assert 'created_at" TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP' in rendered
    assert "'NOW()'" not in rendered


def test_expression_rendering_keeps_cascade_actions() -> None:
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
    """Each type the model can declare is expressible by the renderer.

    A type that exists in the model but not in the renderer would only surface
    when a migration-free rebuild hit it in production.
    """
    from rhosocial.github_actions_tracker.schema.model import Column

    column = Column("probe", column_type, nullable=False)

    # The expression path builds the type node; a missing mapping raises here.
    node = ddl_postgres._data_type(column)
    assert node is not None
    assert expected in ddl_postgres.render_create_table(
        Table(
            name="t",
            columns=(
                Column("id", ColumnType.SERIAL, primary_key=True, nullable=False),
                column,
            ),
        )
    )


def test_varchar_length_is_honoured() -> None:
    from rhosocial.github_actions_tracker.schema.model import Column

    assert "VARCHAR(42)" in ddl_postgres.render_create_table(
        Table(
            name="t",
            columns=(
                Column("id", ColumnType.SERIAL, primary_key=True, nullable=False),
                Column("probe", ColumnType.VARCHAR, length=42),
            ),
        )
    )


# ---------------------------------------------------------------------------
# Partitioning
# ---------------------------------------------------------------------------


def _statement_for(table_name: str) -> str:
    for statement in _rendered():
        if statement.startswith(f'CREATE TABLE IF NOT EXISTS "{table_name}"'):
            return statement
    raise AssertionError(f"{table_name} is not rendered")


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
    library is explicit that a natural key must be backed by a unique
    constraint, and equally explicit that it will not inspect the schema for
    one -- so the declaration here *is* the guarantee, for the concurrent
    insert in particular: two deliveries racing on the same path both insert
    while nothing constrains them, and ``find_one_or_create``'s recovery has no
    violation to recover from.

    A database created before this declaration keeps the shape it was built
    with (``CREATE TABLE IF NOT EXISTS``, no migrations), which is why
    ``scripts/add_workflow_path_key.py`` exists; that the constraint reaches new
    databases is what this pins.
    """
    workflows = _statement_for("ghat_workflows")
    assert 'UNIQUE ("repository_id", "workflow_id")' in workflows
    assert 'UNIQUE ("repository_id", "path")' in workflows


def test_repository_access_is_a_join_table_not_an_owner_column() -> None:
    """A repository is global; who may use it is a relation, not a column.

    One repository row serves every registered user, so an owner column on
    ``ghat_repositories`` could only ever name one of them. The pair is unique
    (two registrations of one user and repository are one row) and both ends
    cascade -- access has no meaning without either.
    """
    repositories = _statement_for("ghat_repositories")
    assert '"user_id"' not in repositories

    access = _statement_for("ghat_user_repositories")
    assert 'UNIQUE ("user_id", "repository_id")' in access
    assert 'REFERENCES "ghat_users"' in access
    assert 'REFERENCES "ghat_repositories"' in access
    assert '"registered_at" TIMESTAMP WITH TIME ZONE NOT NULL' in access


def test_the_capture_queue_target_key_treats_a_null_job_as_one_value() -> None:
    """A run-level row has no job id, and PostgreSQL's default would let it repeat.

    ``UNIQUE (kind, run_id, job_id)`` without ``NULLS NOT DISTINCT`` does not
    dedupe a run archive at all: every NULL is distinct from every other NULL.
    The index is what makes a redelivery one row.
    """
    statements = [item for item in _rendered() if "uq_capture_jobs_target" in item]
    assert len(statements) == 1
    assert '"job_id"' in statements[0]
    assert "NULLS NOT DISTINCT" in statements[0]


def test_drop_order_covers_every_table_and_legacy_name() -> None:
    """A reset must drop everything, including names this schema retired."""
    dropped = " ".join(ddl_postgres.drop_statements(SCHEMA))
    for name in EXPECTED_TABLES:
        assert f'"{name}"' in dropped
    assert '"ghat_github_tokens"' in dropped


def test_drops_the_parent_not_each_partition() -> None:
    """One drop per table: a partitioned parent takes its partitions with it, so
    teardown never has to know the table became a partition set."""
    statements = ddl_postgres.drop_statements(SCHEMA)
    assert len(statements) == len(EXPECTED_TABLES) + len(SCHEMA.legacy_tables)
    assert not any("_2026_" in statement for statement in statements)
