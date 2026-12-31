# tests/app/test_identity_modes.py
"""Two identity modes, one code base: neither imports the other's stack.

The tracker runs on python-agentplane, but python-user is an **optional**
dependency: a ``local`` deployment installs it to run the standalone identity,
while an ``agentplane`` deployment never touches it. This module pins the
optionality so neither mode can quietly become a hard requirement of the
package:

1. no literal ``import`` of ``rhosocial.user`` anywhere in ``src`` -- the one
   adapter that needs it imports it dynamically and reports a clear error when
   absent;
2. settings construct with no OAuth/issuer configuration at all;
3. the package declares no hard dependency on ``rhosocial-user``: an optional
   integration belongs to an extra, never to ``dependencies``.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src" / "rhosocial" / "github_actions_tracker"
PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"
OPTIONAL_MODULES = ("rhosocial.user",)

#: The modules that may name the optional library, and only as a dynamic
#: import: they are the ones that translate its absence into a clear error.
DYNAMIC_IMPORT_SITES = frozenset(
    {
        Path("authorization/local.py"),
        Path("adapters/web/local_login.py"),
        Path("models/impl/postgres/identity.py"),
    }
)


def _runtime_imports(tree: ast.AST) -> list[str]:
    """Every module imported at runtime (a TYPE_CHECKING block is skipped)."""
    found: list[str] = []

    class Collector(ast.NodeVisitor):
        def visit_If(self, node: ast.If) -> None:
            test = node.test
            is_type_checking = (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
                isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
            )
            if is_type_checking:
                for child in node.orelse:
                    self.visit(child)
                return
            self.generic_visit(node)

        def visit_Import(self, node: ast.Import) -> None:
            found.extend(alias.name for alias in node.names)

        def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
            if node.module:
                found.append(node.module)

    Collector().visit(tree)
    return found


def test_no_module_imports_the_optional_library_statically() -> None:
    """Mode ``agentplane`` must install and run without python-user."""
    offenders: list[str] = []
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for module in _runtime_imports(tree):
            if any(module == name or module.startswith(name + ".") for name in OPTIONAL_MODULES):
                offenders.append(f"{path.relative_to(SRC)}: {module}")
    assert not offenders, (
        "python-user is optional. Import it dynamically from the adapter that "
        "declares the optionality, and name the missing package in the error:\n"
        + "\n".join(offenders)
    )


def test_the_optional_library_is_named_only_by_dynamic_import() -> None:
    """The literals that reach it live in the three declared adapters."""
    offenders: list[str] = []
    for path in SRC.rglob("*.py"):
        relative = path.relative_to(SRC)
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                continue
            if (
                any(
                    node.value == name or node.value.startswith(name + ".")
                    for name in OPTIONAL_MODULES
                )
                and relative not in DYNAMIC_IMPORT_SITES
            ):
                offenders.append(f"{relative}:{node.lineno}: {node.value}")
    assert (
        not offenders
    ), "name the optional library only in the adapters that declare it " "optional:\n" + "\n".join(
        offenders
    )


def test_settings_need_no_oauth_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ``local`` deployment is configured by a database and a session secret."""
    import os

    for name in [key for key in os.environ if key.startswith(("GHAT_", "AP_", "KEYCLOAK"))]:
        monkeypatch.delenv(name, raising=False)

    from rhosocial.github_actions_tracker.config import Settings

    settings = Settings()
    # No field of the settings is an issuer, realm or client secret: the console
    # coordinates belong to the identity block alone.
    names = set(settings.__dataclass_fields__)
    for prefix in ("database", "pool", "service", "logs", "capture", "auth"):
        assert prefix in names
    assert not any("keycloak" in name or "issuer" in name for name in names)


def test_python_user_is_not_a_hard_dependency() -> None:
    """An optional integration is an extra, never a line in ``dependencies``."""
    import tomllib

    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    dependencies = data["project"].get("dependencies", [])
    assert not any(
        dep.lower().startswith("rhosocial-user") for dep in dependencies
    ), "python-user must stay optional; declare it in an extra instead."
