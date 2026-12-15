# tests/app/test_no_hand_written_sql.py
"""The production code never spells SQL.

Data access is defined as ActiveRecord models and encapsulated through the model
and query-builder API; adapters call controllers, controllers call models. A SQL
string literal in ``src`` means some layer reached around that, so the guard
scans the source for statement-shaped string constants.

The schema package is the one exception, and it is temporary: DDL is rendered
by the library's expression system from the schema described as data. The
migration path is the only place allowed to talk about statements.

Docstrings are not scanned -- prose may name a statement without executing one.
Tests are not scanned either: a fixture may seed a row with a statement, and
that is developer tooling, not the product.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "rhosocial" / "github_actions_tracker"
#: Packages allowed to render DDL through the backend expression system.
EXEMPT = ("schema",)

#: Statement shapes, not words: "update the row" in an error message is fine,
#: "UPDATE t SET ..." is not.
_SQL = re.compile(
    r"(\bSELECT\b.+?\bFROM\b"
    r"|\bINSERT\s+INTO\b"
    r"|\bUPDATE\s+\w+\s+SET\b"
    r"|\bDELETE\s+FROM\b"
    r"|\bCREATE\s+(TABLE|INDEX|DATABASE|EXTENSION)\b"
    r"|\bDROP\s+(TABLE|DATABASE)\b"
    r"|\bALTER\s+TABLE\b"
    r"|\bTRUNCATE\s+\w+"
    r"|\bpg_\w+\s*\()",
    re.IGNORECASE | re.DOTALL,
)


def _docstring_ids(tree: ast.AST) -> set[int]:
    """Ids of the string nodes that are docstrings rather than values."""
    ids: set[int] = set()
    owners = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    for node in ast.walk(tree):
        if not isinstance(node, owners) or not node.body:
            continue
        first = node.body[0]
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            ids.add(id(first.value))
    return ids


def _strings(tree: ast.AST) -> list[str]:
    """Every non-docstring string literal, f-string fragments included."""
    skip = _docstring_ids(tree)
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in skip:
                found.append(node.value)
        elif isinstance(node, ast.JoinedStr):
            found.extend(
                part.value
                for part in node.values
                if isinstance(part, ast.Constant) and isinstance(part.value, str)
            )
    return found


def test_no_sql_statement_appears_in_the_production_source() -> None:
    """A statement literal outside ``schema/`` is a layer that went around the ORM."""
    offenders: list[str] = []
    for path in SRC.rglob("*.py"):
        relative = path.relative_to(SRC)
        if relative.parts and relative.parts[0] in EXEMPT:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for text in _strings(tree):
            match = _SQL.search(text)
            if match:
                snippet = " ".join(match.group(0).split())[:60]
                offenders.append(f"{relative}: {snippet!r}")
    assert not offenders, (
        "SQL belongs in ActiveRecord models and query builders, not in string literals.\n"
        "Define the operation on the model (or a controller row class) instead:\n"
        + "\n".join(offenders)
    )
