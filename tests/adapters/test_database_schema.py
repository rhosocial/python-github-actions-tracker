# tests/adapters/test_database_schema.py
"""The schema an application owns: selected at connect time, created at boot."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from rhosocial.github_actions_tracker.config import DatabaseSettings
from rhosocial.github_actions_tracker.database import _startup_options
from rhosocial.github_actions_tracker.schema import schema_statement


def _settings(schema: str) -> SimpleNamespace:
    return SimpleNamespace(database=DatabaseSettings(schema_name=schema))


def test_a_private_schema_is_selected_once_as_a_startup_option() -> None:
    options = _startup_options(_settings("ghat"))

    # One physical connection, one search_path: no SET per statement, and no
    # schema name in the queries or in the DDL.
    assert options == {"timezone": "UTC", "search_path": "ghat,public"}


def test_public_keeps_the_servers_default_path() -> None:
    for schema in ("public", "", "   "):
        assert _startup_options(_settings(schema)) == {"timezone": "UTC"}


def test_the_schema_statement_is_created_before_the_tables() -> None:
    assert schema_statement("ghat") == 'CREATE SCHEMA IF NOT EXISTS "ghat"'
    # public exists in every database; creating it is not this application's job.
    assert schema_statement("public") is None
    assert schema_statement("") is None


def test_a_schema_name_is_an_identifier_not_a_value() -> None:
    with pytest.raises(ValueError):
        schema_statement("ghat; DROP SCHEMA public CASCADE")


def test_the_schema_setting_comes_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GHAT_DB_SCHEMA", "tracker_smoke")

    assert DatabaseSettings.from_env().schema_name == "tracker_smoke"
