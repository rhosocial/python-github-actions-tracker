# tests/app/test_identity_modes.py
"""Two identity modes, one code base: the static token is the floor.

The tracker always runs on python-agentplane, but python-user and Keycloak are
*optional*: a single user deploys with ``GHAT_API_KEY`` and manages rows from
the CLI, while a small organisation adds the Keycloak/OAuth line. This module
pins the optionality so OAuth work cannot quietly make the static mode depend
on it:

1. no runtime import of ``rhosocial.user`` anywhere in ``src`` (a type-only
   import is allowed -- it costs no installation);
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


def test_business_code_never_imports_the_optional_identity_library() -> None:
    """Mode A must install without python-user; only an optional adapter may."""
    offenders: list[str] = []
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for module in _runtime_imports(tree):
            if any(module == name or module.startswith(name + ".") for name in OPTIONAL_MODULES):
                offenders.append(f"{path.relative_to(SRC)}: {module}")
    assert not offenders, (
        "python-user is an optional integration (mode B). Import it lazily from an "
        "optional adapter, or keep it under TYPE_CHECKING:\n" + "\n".join(offenders)
    )


def test_settings_need_no_oauth_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mode A is configured by a database URL and an API key, nothing else."""
    import os

    for name in [key for key in os.environ if key.startswith(("GHAT_", "AP_", "KEYCLOAK"))]:
        monkeypatch.delenv(name, raising=False)

    from rhosocial.github_actions_tracker.config import Settings

    settings = Settings()
    # No field of the settings is an issuer, realm or client secret: the static
    # token mode has nothing OAuth-shaped to fill in.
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
    ), "python-user must stay optional (mode B); declare it in an extra instead."
