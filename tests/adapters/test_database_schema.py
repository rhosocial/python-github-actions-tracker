# tests/adapters/test_database_schema.py
"""The schema an application owns: selected at connect time, applied by a deploy."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from rhosocial.activerecord.backend.impl.postgres.dialect import PostgresDialect

from rhosocial.github_actions_tracker.config import DatabaseSettings
from rhosocial.github_actions_tracker.database import _startup_options
from rhosocial.github_actions_tracker.models.impl.postgres import schema, schema_identifier


def _settings(schema: str) -> SimpleNamespace:
    return SimpleNamespace(database=DatabaseSettings(schema_name=schema))


def test_a_private_schema_is_selected_once_as_a_startup_option() -> None:
    options = _startup_options(_settings("ghat"))

    # One physical connection, one search_path: no SET per statement, and no
    # schema name in the queries.
    assert options == {"timezone": "UTC", "search_path": "ghat,public"}


def test_public_keeps_the_servers_default_path() -> None:
    for schema_name in ("public", "", "   "):
        assert _startup_options(_settings(schema_name)) == {"timezone": "UTC"}


def test_the_schema_named_query_creates_the_schema_before_the_tables() -> None:
    """The name is an identifier the deploy passes to a named query.

    ``public`` exists in every database, so it is not created -- and an empty
    name means "place objects unqualified", the same thing.
    """
    assert schema_identifier("ghat") == "ghat"
    assert schema_identifier("public") is None
    assert schema_identifier("") is None

    dialect = PostgresDialect(schema.POSTGRES_VERSION)
    assert schema.create_schema(dialect, "ghat").to_sql()[0] == (
        'CREATE SCHEMA IF NOT EXISTS "ghat"'
    )


def test_a_schema_name_is_an_identifier_not_a_value() -> None:
    with pytest.raises(ValueError):
        schema_identifier("ghat; DROP SCHEMA public CASCADE")


def test_the_schema_setting_comes_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GHAT_DB_SCHEMA", "tracker_smoke")

    assert DatabaseSettings.from_env().schema_name == "tracker_smoke"
