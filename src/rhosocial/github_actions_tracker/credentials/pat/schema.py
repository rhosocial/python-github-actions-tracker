# src/rhosocial/github_actions_tracker/credentials/pat/schema.py
"""Schema contribution of the PAT provider.

The table is defined once, in :mod:`models.impl.postgres.model` (``PAT_SCHEMA``),
so the provider and the whole-schema migration see one definition. This module is
the seam the provider registry reads: it names the table this provider owns and
the **named queries** that create it.

It deliberately carries no rendered SQL. A second rendering of the same table
could only ever be *nearly* the same schema -- and the deploy applies the named
queries for every table, this one included, so a copy here would be a fragment
nobody runs.
"""

from __future__ import annotations

from ...models.impl.postgres.migration import NamedStatement
from ...models.impl.postgres.model import PAT_SCHEMA

#: The table this provider owns.
TABLE = PAT_SCHEMA

#: Table names this provider owns, for teardown ordering.
TABLES: tuple[str, ...] = (PAT_SCHEMA.name,)

#: The named queries that create this provider's table, table first and its
#: indexes after it. The same :class:`NamedStatement` shape provisioning plans
#: with, so a caller that wants this provider in isolation applies exactly the
#: statements the whole-schema deploy does.
STATEMENTS: tuple[NamedStatement, ...] = (
    NamedStatement("create_table", {"table": PAT_SCHEMA.name}),
    *(NamedStatement("create_index", {"index": index.name}) for index in PAT_SCHEMA.indexes),
)

__all__ = ["STATEMENTS", "TABLE", "TABLES"]
