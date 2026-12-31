# src/rhosocial/github_actions_tracker/models/impl/postgres/__init__.py
"""This project's schema, for the one supported vendor backend.

PostgreSQL is the only backend this release supports, so the schema lives here
-- one vendor directory under ``models/impl``, and a second vendor would be a
sibling package. Three pieces, and each has exactly one job:

* :mod:`models.impl.postgres.model` -- **what** the schema is, as
  dialect-neutral data;
* :mod:`models.impl.postgres.schema` -- **how** PostgreSQL spells it: plain
  functions that take the dialect and return typed DDL statements, addressable
  by dotted name so the backend CLI can apply them;
* :mod:`models.impl.postgres.migration` -- **which** of them a deploy applies,
  in what order.

Nothing here creates a table on its own. That is deliberate: the ActiveRecord
line has no cross-backend ``create_table`` / ``drop_table`` conveniences, so an
application binds the backend's dialect and lets it render the statement. A
deploy (the container's init scripts, CI, an operator) runs those named
queries; the running service only *reads* the catalogue, through
:func:`missing_tables`.

This package does not import ``credentials``: the provider tables are part of
:data:`SCHEMA` as data, and the provider reads its own table from here. The
dependency runs one way -- provider -> schema -- which is what keeps the core
unaware of any provider's columns.
"""

from __future__ import annotations

import re
from typing import Any

from .model import (
    CORE_SCHEMA,
    PAT_SCHEMA,
    SCHEMA,
    Column,
    ColumnType,
    ForeignKey,
    Index,
    OnDelete,
    Schema,
    Table,
    UniqueConstraint,
)

#: Every table, dependants first: the order a teardown must delete in.
TABLES: tuple[str, ...] = SCHEMA.drop_order()

#: Retired table names, dropped on reset so an upgraded database keeps no
#: orphans. This project has no migrations.
LEGACY_TABLES: tuple[str, ...] = SCHEMA.legacy_tables

#: Provider-owned table names, appended after the core ones.
PROVIDER_TABLES: tuple[str, ...] = tuple(table.name for table in SCHEMA.provider_tables)

#: Extensions this service enables rather than assumes. A PostgreSQL cluster
#: ships these as *available* (``pg_available_extensions``) and *installed*
#: (``pg_extension``) are two different lists -- "the server has it" and "this
#: database can use it". The difference is exactly where a deployment fails with
#: "operator error: type trigram does not exist" instead of a degraded feature,
#: so the enabling is provisioning's to do (``enable_extension``).
#:
#: Spelled here rather than imported from :mod:`models.impl.postgres.schema`:
#: this package imports no submodule of the renderer, so the backend CLI's
#: ``--list`` heuristic can still tell the module path from an attribute of the
#: package. Keep the two lists equal.
REQUIRED_EXTENSIONS: tuple[str, ...] = ("pg_trgm",)

_SCHEMA_NAME = re.compile(r"^[a-z_][a-z0-9_]*$")


def schema_identifier(name: str) -> str | None:
    """Validate a configured schema name; ``None`` for ``public``.

    The name is an identifier, not a value: it comes from configuration and is
    validated here rather than quoted blindly. ``public`` already exists in every
    database, so provisioning does not create it.

    Raises:
        ValueError: The name is not a schema identifier.
    """
    name = str(name or "").strip()
    if not name or name == "public":
        return None
    if not _SCHEMA_NAME.match(name):
        raise ValueError(f"not a schema identifier: {name!r}")
    return name


async def missing_tables(backend: Any, *, schema: str) -> tuple[str, ...]:
    """Return the tables of this schema that the connected database lacks.

    This is the first-boot test used by the container's init.d runner and by
    ``rhosocial-github-actions-tracker-db is-initialized``: a database counts as
    initialized once every table exists. Partial schemas are reported in full,
    so a re-run of the deploy's named queries is what repairs them.

    A read, and only a read: the boot path must be able to answer without
    creating anything, so that DDL stays a deploy decision.

    The catalogue is read through the backend's introspector -- its typed
    ``TableListQueryStatement``, rendered by the PostgreSQL dialect -- rather
    than a statement spelled here. A hand-written ``information_schema`` query
    would be a second definition of "what tables exist", and the one thing this
    application may not write itself is SQL.

    Args:
        backend: The connected PostgreSQL backend whose catalogue is read.
        schema: The schema this deployment placed its tables in; empty asks the
            backend's own default schema (``public`` unless configured). It is
            spelled by the same :func:`schema_identifier` the deploy uses, so the
            boot check and ``db init`` cannot disagree about where the tables
            live.

    Raises:
        UnsupportedFeatureError: This backend does not do table introspection.
    """
    present = {
        table.name for table in await backend.introspector.list_tables(schema=schema or None)
    }
    # The standalone identity's tables are part of this deployment's schema
    # whenever the optional library is installed, so a local login that cannot
    # work yet is reported here instead of failing on its first attempt.
    from .identity import IdentityTables

    expected = (*TABLES, *IdentityTables.table_names())
    return tuple(name for name in expected if name not in present)


__all__ = [
    "CORE_SCHEMA",
    "LEGACY_TABLES",
    "PAT_SCHEMA",
    "PROVIDER_TABLES",
    "REQUIRED_EXTENSIONS",
    "SCHEMA",
    "TABLES",
    "Column",
    "ColumnType",
    "ForeignKey",
    "Index",
    "OnDelete",
    "Schema",
    "Table",
    "UniqueConstraint",
    "missing_tables",
    "schema_identifier",
]
