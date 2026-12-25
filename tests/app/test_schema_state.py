# tests/app/test_schema_state.py
"""The first-boot test used by the init.d runner.

``missing_tables`` must answer from the catalog alone -- no DDL, no writes --
because the entrypoint calls it on every start to decide whether this is the
first boot. Both row shapes the backends can return are accepted, and the
optional standalone identity's tables count too when the library is installed:
a local deployment whose ``users`` table is absent cannot sign anyone in.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any

from rhosocial.github_actions_tracker.schema import TABLES, missing_tables
from rhosocial.github_actions_tracker.schema.identity import IdentityTables

#: The tables a complete deployment owns: this schema's, plus the optional
#: identity's when the library that declares them is installed.
EXPECTED = (*TABLES, *IdentityTables.table_names())


class _Result:
    def __init__(self, data: Sequence[Any]) -> None:
        self.data = data


class _Backend:
    """Minimal stand-in: records the statement and returns fixed rows."""

    def __init__(self, rows: Sequence[Any]) -> None:
        self.rows = rows
        self.statements: list[str] = []

    async def execute(self, statement: str) -> _Result:
        self.statements.append(statement)
        return _Result(self.rows)


def test_a_complete_schema_has_nothing_missing() -> None:
    backend = _Backend([(name,) for name in EXPECTED])

    assert asyncio.run(missing_tables(backend)) == ()
    assert "information_schema.tables" in backend.statements[0]


def test_partial_schemas_are_reported_in_full() -> None:
    present = [name for name in EXPECTED if name != "ghat_pat_credentials"]
    backend = _Backend([(name,) for name in present])

    assert asyncio.run(missing_tables(backend)) == ("ghat_pat_credentials",)


def test_mapping_rows_are_accepted() -> None:
    backend = _Backend([{"table_name": name} for name in EXPECTED])

    assert asyncio.run(missing_tables(backend)) == ()


def test_a_missing_identity_table_is_reported() -> None:
    """A local login that cannot work is a missing schema, not a runtime surprise."""
    if not IdentityTables.table_names():
        return
    present = [name for name in EXPECTED if name != "local_tokens"]
    backend = _Backend([(name,) for name in present])

    assert asyncio.run(missing_tables(backend)) == ("local_tokens",)
