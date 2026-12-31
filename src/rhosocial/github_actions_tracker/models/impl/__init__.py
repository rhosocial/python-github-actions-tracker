# src/rhosocial/github_actions_tracker/models/impl/__init__.py
"""Backend-specific halves of the models, one vendor directory each.

The tables are declared once, in :mod:`models.impl.postgres.model` as
dialect-neutral data, and PostgreSQL is the only vendor this release supports.
A second vendor would be a sibling package beside ``postgres``, never a branch
inside this one: nothing here guesses which backend a deployment runs, and the
renderer for each dialect is that dialect's own typed DDL, not a second
spelling of the schema here.

This package imports nothing; the vendor packages are imported by name
(:mod:`models.impl.postgres` for the boot check, its ``migration`` and
``schema`` modules for a deploy).
"""

__all__: list[str] = []
