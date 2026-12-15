# tests/cli/test_db_cleanup.py
"""The cleanup command says which of its two shapes is the cheap one.

``db cleanup --logs-before`` still works -- a pre-partition database has rows to
delete -- but the log tables are partitioned now, and a row-by-row delete is the
expensive shape of an intent the partition command answers in one metadata
operation. The deprecation note is the whole point of this test: an operator who
runs the old flag must be told about the new one, not quietly served the slower
path.

The deletes themselves run through the models, so the test binds them (``bound``)
and lets the command borrow that connection: there is nothing to seed, because
what is asserted here is the wording, not the rows.
"""

from __future__ import annotations

import argparse
from contextlib import asynccontextmanager
from typing import Any


class _BoundDatabase:
    """A database whose scope is the test's already-bound backend."""

    @asynccontextmanager
    async def connection(self):
        yield None

    async def close(self) -> None:
        return None


def _args(**overrides: Any) -> argparse.Namespace:
    values = {
        "runs_before": None,
        "logs_before": None,
        "deliveries_before": None,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


async def _run(monkeypatch, args: argparse.Namespace) -> None:
    from rhosocial.github_actions_tracker import database as database_module
    from rhosocial.github_actions_tracker.adapters.cli import db as db_cli

    async def _create() -> _BoundDatabase:
        return _BoundDatabase()

    monkeypatch.setattr(database_module.Database, "create", _create)
    await db_cli.cmd_cleanup(args)


async def test_logs_before_points_at_the_partitioned_path(bound, monkeypatch, capsys) -> None:
    """The deprecation note names the flag to use instead, before any deletion."""
    await _run(monkeypatch, _args(logs_before="365d"))

    said = capsys.readouterr().out
    assert "partitions --drop-before" in said


async def test_the_other_flags_do_not_claim_a_deprecation(bound, monkeypatch, capsys) -> None:
    """Only the log flag is superseded; ``--runs-before`` and the delivery ledger
    stay as they are, so they must not inherit the note."""
    await _run(monkeypatch, _args(runs_before="90d", deliveries_before="30d"))

    said = capsys.readouterr().out
    assert "partitions --drop-before" not in said
