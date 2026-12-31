# src/rhosocial/github_actions_tracker/models/impl/postgres/identity.py
"""The standalone identity's tables, as the library's own named queries.

A ``local`` deployment signs people in through ``rhosocial-user``, whose tables
(``users``, ``user_infos``, ``password_auths``, ``local_tokens``) must exist in
the same schema this service owns.  They are **not** declared here: the library
owns their shape, and there is one definition of it -- its named queries in
``rhosocial.user.models.impl.postgres.schema``.  This module only answers "which of them does
this deployment apply, with which schema".

Why through this class at all, instead of importing the library in
:mod:`models.impl.postgres.migration`:

* the dependency is **optional**, and the deploy path (``db init``,
  ``db schema --commands``) must keep working on an installation that never
  adopted the extra.  Absence is answered as "no identity tables", not as an
  import error;
* ``schema=`` must be the deployment's own schema on **every** statement, the
  foreign keys included.  The library implements that qualification once; this
  module passes the name, never renders a statement itself.

The imports are dynamic on purpose: an ``import`` statement of the optional
package anywhere in ``src`` would make the tracker install depend on it.
"""

from __future__ import annotations

import importlib
import importlib.util
from typing import Any

__all__ = ["IdentityTables"]

#: The library modules that register the tables this deployment adopts.  Import
#: order is creation order: ``users`` must be registered before the tables that
#: reference it.
MODULES: tuple[str, ...] = (
    "rhosocial.user.models.identity.models",
    "rhosocial.user.models.identity.profile",
    "rhosocial.user.models.identity.password",
    "rhosocial.user.models.identity.token",
)

#: The tables of the standalone identity, parents first.
TABLE_NAMES: tuple[str, ...] = (
    "users",
    "user_infos",
    "password_auths",
    "local_tokens",
)


class IdentityTables:
    """The optional identity schema, expressed through the library's queries.

    Every method is a no-op on an installation without ``rhosocial-user``: the
    tracker's own schema is complete without it, and a deploy that never runs a
    local login has no reason to create tables it will not read.
    """

    MODULES = MODULES
    TABLES = TABLE_NAMES
    QUERIES = "rhosocial.user.models.impl.postgres.schema"

    @classmethod
    def available(cls) -> bool:
        """Whether the deployment can apply the identity tables at all."""
        try:
            return importlib.util.find_spec(cls.QUERIES) is not None
        except (ImportError, ModuleNotFoundError, ValueError):
            return False

    @classmethod
    def table_names(cls) -> tuple[str, ...]:
        """The identity tables this deployment would own, or none."""
        return cls.TABLES if cls.available() else ()

    @classmethod
    def create_steps(
        cls, dialect: Any, schema_name: str = ""
    ) -> tuple[tuple[str, dict[str, Any]], ...]:
        """``((dotted name, params), ...)`` that create every identity table.

        The library decides whether an index travels inline with ``CREATE
        TABLE`` on this dialect or as its own statement, so the steps are read
        from ``NamedStatements.create_steps`` rather than assumed here.

        Args:
            dialect: The backend dialect that will render the statements.
            schema_name: The schema every table **and every referenced table**
                is qualified with. Empty keeps names unqualified.
        """
        if not cls.available():
            return ()
        cls._register()
        queries = importlib.import_module(cls.QUERIES)
        schema = schema_name or None
        steps: list[tuple[str, dict[str, Any]]] = []
        for table in cls.TABLES:
            for dotted, params in queries.NamedStatements.create_steps(
                table, dialect, schema=schema
            ):
                # The tracker's provisioning is rerunnable (``db init`` on a live
                # database), so the table step is asked to be idempotent as well.
                # The library's helper states the shape, not the flag; the
                # parameter belongs to its own ``create_table`` query.
                if dotted.endswith(".create_table"):
                    params = {**params, "if_not_exists": True}
                steps.append((dotted, params))
        return tuple(steps)

    @classmethod
    def drop_steps(cls, schema_name: str = "") -> tuple[tuple[str, dict[str, str]], ...]:
        """``((dotted name, params), ...)`` that remove every identity table."""
        if not cls.available():
            return ()
        cls._register()
        queries = importlib.import_module(cls.QUERIES)
        schema = schema_name or None
        return tuple(
            step
            for table in reversed(cls.TABLES)
            for step in queries.NamedStatements.drop_steps(table, schema=schema)
        )

    @classmethod
    def _register(cls) -> None:
        """Import the modules that register the four tables as DDL sources."""
        for name in cls.MODULES:
            importlib.import_module(name)
