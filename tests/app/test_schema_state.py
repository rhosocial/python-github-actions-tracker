# tests/app/test_schema_state.py
"""The first-boot test used by the init.d runner.

``missing_tables`` must answer from the catalogue alone -- no DDL, no writes,
no statement of its own -- because the entrypoint calls it on every start to
decide whether this is the first boot. The catalogue is read through the
backend's typed introspector (``list_tables``), which is why the fake here has
an introspector and no ``execute``: a raw ``information_schema`` query would be
a second definition of "what tables exist".

The schema is named by the caller, spelled by the same ``schema_identifier`` the
deploy uses, so the boot check and ``db init`` cannot disagree about where the
tables live.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

from rhosocial.github_actions_tracker.models.impl.postgres import TABLES, missing_tables
from rhosocial.github_actions_tracker.models.impl.postgres.identity import IdentityTables

#: The tables a complete deployment owns: this schema's, plus the optional
#: identity's when the library that declares them is installed.
EXPECTED = (*TABLES, *IdentityTables.table_names())


class _Table:
    """One catalogue row, as ``IntrospectionTableInfo`` exposes it."""

    def __init__(self, name: str) -> None:
        self.name = name


class _Introspector:
    """Minimal stand-in: records the schema it was asked about."""

    def __init__(self, names: Sequence[str]) -> None:
        self.names = names
        self.schemas: list[str | None] = []

    async def list_tables(self, schema: str | None = None):  # noqa: ANN202
        self.schemas.append(schema)
        return [_Table(name) for name in self.names]


class _Backend:
    """Minimal stand-in: an introspector, and nothing that writes SQL."""

    def __init__(self, names: Sequence[str]) -> None:
        self.introspector = _Introspector(names)


def test_a_complete_schema_has_nothing_missing() -> None:
    backend = _Backend(EXPECTED)

    assert asyncio.run(missing_tables(backend, schema="ghat")) == ()
    # The schema the deployment configured is the one that was read.
    assert backend.introspector.schemas == ["ghat"]


def test_the_public_schema_asks_the_backends_own_default() -> None:
    """``schema_identifier`` answers ``None`` for ``public``, so the caller passes ''."""
    backend = _Backend(EXPECTED)

    assert asyncio.run(missing_tables(backend, schema="")) == ()
    assert backend.introspector.schemas == [None]


def test_partial_schemas_are_reported_in_full() -> None:
    present = [name for name in EXPECTED if name != "ghat_pat_credentials"]
    backend = _Backend(present)

    assert asyncio.run(missing_tables(backend, schema="ghat")) == ("ghat_pat_credentials",)


def test_a_missing_identity_table_is_reported() -> None:
    """A local login that cannot work is a missing schema, not a runtime surprise."""
    if not IdentityTables.table_names():
        return
    present = [name for name in EXPECTED if name != "local_tokens"]
    backend = _Backend(present)

    assert asyncio.run(missing_tables(backend, schema="ghat")) == ("local_tokens",)
