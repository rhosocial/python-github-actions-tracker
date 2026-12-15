# tests/core/test_credential_seam.py
"""The credential kind is a seam, and the webhook path stays below the identity layer.

Two static claims, each of which a future change could quietly break:

* **A provider's kind is owned by the provider.** The registry persists that
  string in ``ghat_repository_bindings.provider_kind``; every other module asks
  the registry (or the provider object) instead of spelling ``"pat"``. That is
  what makes a second provider -- a GitHub App installation token -- additive
  rather than a branch through the core. The scan allows the literal only under
  the PAT provider's own package and model.
* **The webhook path imports no user or credential model.** A delivery is
  handled for a repository, never for a person: its credential is the
  repository-level binding, and the user directory is not consulted at all. The
  runtime half of this rule (a counting fake that fails on any read) lives in
  ``test_credential_layers.py``; this half keeps the import itself from
  appearing.

A ``TYPE_CHECKING`` import is allowed: naming a model in an annotation costs no
access. What is forbidden is an import that executes.
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "rhosocial" / "github_actions_tracker"
PACKAGE = "rhosocial.github_actions_tracker"

#: The only places allowed to spell a provider kind literally: the provider's
#: own package, and the model that declares its table.
PROVIDER_HOMES = ("credentials/pat/", "models/pat_credential.py")

#: Files on the webhook/background path. They receive their GitHub services
#: from the composition root; resolving a credential is the service's business.
WEBHOOK_PATH = (
    "controllers/webhook.py",
    "controllers/capture.py",
    "authorization/loader.py",
)

#: Modules the webhook path must not import at runtime. ``models`` itself is
#: allowed where a file legitimately reads, say, the webhook ledger.
FORBIDDEN_IMPORTS = (
    f"{PACKAGE}.models.user",
    f"{PACKAGE}.models.user_repository",
    f"{PACKAGE}.models.pat_credential",
    f"{PACKAGE}.models.binding",
    f"{PACKAGE}.credentials",
)


def _docstrings(tree: ast.AST) -> set[int]:
    """Node ids of string constants that are docstrings, not code."""
    found: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = getattr(node, "body", [])
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            found.add(id(body[0].value))
    return found


def _kind_literals(source: str) -> list[int]:
    """Line numbers of executable string constants equal to the PAT kind."""
    tree = ast.parse(source)
    docstrings = _docstrings(tree)
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and node.value == "pat" and id(node) not in docstrings
    ]


def _offenders() -> dict[str, list[int]]:
    """Every file outside the provider homes that spells the kind literally."""
    found: dict[str, list[int]] = {}
    for path in sorted(SRC.rglob("*.py")):
        relative = path.relative_to(SRC).as_posix()
        if any(relative.startswith(home) for home in PROVIDER_HOMES):
            continue
        lines = _kind_literals(path.read_text(encoding="utf-8"))
        if lines:
            found[relative] = lines
    return found


def test_the_kind_literal_lives_only_in_the_provider() -> None:
    offenders = _offenders()

    assert not offenders, (
        "a provider kind is spelled outside its provider; ask the registry "
        "(default_provider / default_provider_kind) or the provider object instead:\n"
        + "\n".join(f"  {path}: lines {lines}" for path, lines in offenders.items())
    )


def test_the_kind_scan_catches_code_but_allows_prose() -> None:
    """Guard the guard: a docstring example is not a branch, an assignment is."""
    source = (
        '"""A provider, e.g. "pat"."""\n'
        'KIND = "pat"\n'
        "def f():\n"
        '    """It may mention "pat" in prose."""\n'
        '    return {"pat": 1}\n'
    )

    assert _kind_literals(source) == [2, 5]


def _absolute(node: ast.ImportFrom, package: str) -> str:
    """Resolve a ``from ...x import y`` to its absolute module name."""
    if node.level == 0:
        return node.module or ""
    kept = package.split(".")[: len(package.split(".")) - (node.level - 1)]
    if node.module:
        kept.append(node.module)
    return ".".join(kept)


def _is_type_checking(test: ast.expr) -> bool:
    if isinstance(test, ast.Name):
        return test.id == "TYPE_CHECKING"
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


class _RuntimeImportCollector(ast.NodeVisitor):
    """Collect runtime imports whose module matches one of ``prefixes``."""

    def __init__(self, package: str, prefixes: tuple[str, ...]) -> None:
        self.package = package
        self.prefixes = prefixes
        self.found: list[str] = []

    def visit_If(self, node: ast.If) -> None:
        if _is_type_checking(node.test):
            for child in node.orelse:
                self.visit(child)
            return
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = _absolute(node, self.package)
        if any(module == prefix or module.startswith(f"{prefix}.") for prefix in self.prefixes):
            self.found.append(f"line {node.lineno}: {module}")


def _runtime_imports(source: str, package: str) -> list[str]:
    collector = _RuntimeImportCollector(package, FORBIDDEN_IMPORTS)
    collector.visit(ast.parse(source))
    return collector.found


def test_the_webhook_path_imports_no_user_or_credential_models() -> None:
    offenders = {}
    for relative in WEBHOOK_PATH:
        path = SRC / relative
        package = ".".join((PACKAGE, *path.relative_to(SRC).with_suffix("").parts[:-1]))
        found = _runtime_imports(path.read_text(encoding="utf-8"), package)
        if found:
            offenders[relative] = found

    assert (
        not offenders
    ), "the webhook path reaches into the identity/credential layer:\n" + "\n".join(
        f"  {path}: {', '.join(found)}" for path, found in offenders.items()
    )


def test_the_webhook_import_scan_sees_runtime_but_not_type_only_imports() -> None:
    """Guard the guard: an annotation is allowed, an executed import is not."""
    source = (
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    from ..models.user import AsyncGhatUser\n"
        "def load():\n"
        "    from ..models.user_repository import AsyncUserRepository\n"
        "    return AsyncUserRepository\n"
    )

    found = _runtime_imports(source, f"{PACKAGE}.controllers")

    assert found == [f"line 5: {PACKAGE}.models.user_repository"]
