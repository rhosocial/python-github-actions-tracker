# tests/app/test_identity_modes.py
"""One deployment, one identity system: the optionality is pinned here.

The tracker always runs on python-agentplane, but python-user and Keycloak are
*optional*: a single user deploys with ``GHAT_API_KEY`` (``static``), a small
organisation adds the Keycloak/OAuth line (``agentplane``), or the deployment
reads the bundled rhosocial-user application directly (``local``). This module
pins the optionality so identity work cannot quietly make one mode depend on
another:

1. only ``authorization/local_identity.py`` may import ``rhosocial.user``, and
   it must do so lazily (the import lives inside a method, not at module level);
2. settings construct with no OAuth/issuer configuration at all;
3. the package declares no hard dependency on ``rhosocial-user``: an optional
   integration belongs to an extra, never to ``dependencies``;
4. the mode is explicit and an ambiguous configuration is refused.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src" / "rhosocial" / "github_actions_tracker"
PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"
OPTIONAL_MODULES = ("rhosocial.user",)
#: The one module allowed to reach the optional identity application, because it
#: is the adapter that exists only in ``GHAT_IDENTITY_MODE=local``.
LOCAL_ADAPTER = Path("authorization") / "local_identity.py"


def _runtime_imports(tree: ast.AST) -> list[tuple[str, bool]]:
    """Every module imported at runtime, with whether it was imported lazily.

    A ``TYPE_CHECKING`` block is skipped entirely (it costs no installation),
    and an import nested in a function or method is marked lazy: that is what
    lets an optional dependency be absent in the other modes.
    """
    found: list[tuple[str, bool]] = []

    class Collector(ast.NodeVisitor):
        def __init__(self) -> None:
            self.depth = 0

        def _visit_function(self, node: ast.AST) -> None:
            self.depth += 1
            self.generic_visit(node)
            self.depth -= 1

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:  # noqa: N815 - ast API
            self._visit_function(node)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:  # noqa: N815
            self._visit_function(node)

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
            found.extend((alias.name, self.depth > 0) for alias in node.names)

        def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
            if node.module:
                found.append((node.module, self.depth > 0))

    Collector().visit(tree)
    return found


def test_only_the_local_adapter_imports_the_identity_application_lazily() -> None:
    """Other modes must install without python-user; the local adapter may not
    make even its own mode depend on an eager import."""
    offenders: list[str] = []
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for module, lazy in _runtime_imports(tree):
            optional = any(
                module == name or module.startswith(name + ".") for name in OPTIONAL_MODULES
            )
            if not optional:
                continue
            relative = path.relative_to(SRC)
            if relative != LOCAL_ADAPTER:
                offenders.append(f"{relative}: {module} (only {LOCAL_ADAPTER} may)")
            elif not lazy:
                offenders.append(f"{relative}: {module} (import it lazily inside a method)")
    assert not offenders, (
        "python-user is an optional integration. Import it lazily from the local "
        "identity adapter, or keep it under TYPE_CHECKING:\n" + "\n".join(offenders)
    )


def test_settings_need_no_oauth_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    """The static mode is configured by a database URL and an API key, nothing else."""
    import os

    for name in [key for key in os.environ if key.startswith(("GHAT_", "AP_", "KEYCLOAK"))]:
        monkeypatch.delenv(name, raising=False)

    from rhosocial.github_actions_tracker.config import Settings

    settings = Settings()
    # No field of the settings is an issuer, realm or client secret: the static
    # token mode has nothing OAuth-shaped to fill in.
    names = set(settings.__dataclass_fields__)
    for prefix in ("database", "identity", "pool", "service", "logs", "capture", "auth"):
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


def _clear_identity_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "GHAT_IDENTITY_MODE",
        "GHAT_OAUTH_ISSUER",
        "GHAT_OAUTH_AUDIENCE",
        "GHAT_IDENTITY_CONNECTION",
        "GHAT_IDENTITY_DB_HOST",
    ):
        monkeypatch.delenv(name, raising=False)


def test_the_default_mode_is_static_and_an_issuer_alone_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing set means static; an issuer without a mode is an error, not a mode."""
    from rhosocial.github_actions_tracker.config import IdentitySettings

    _clear_identity_env(monkeypatch)
    assert IdentitySettings.from_env().mode == "static"

    monkeypatch.setenv("GHAT_OAUTH_ISSUER", "https://auth.example/realms/r")
    with pytest.raises(ValueError, match="GHAT_IDENTITY_MODE"):
        IdentitySettings.from_env()


@pytest.mark.parametrize("mode", ["static", "agentplane", "local"])
def test_an_explicit_mode_is_honoured(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    from rhosocial.github_actions_tracker.config import IdentitySettings

    _clear_identity_env(monkeypatch)
    monkeypatch.setenv("GHAT_IDENTITY_MODE", mode)
    if mode == "agentplane":
        monkeypatch.setenv("GHAT_OAUTH_ISSUER", "https://auth.example/realms/r")

    assert IdentitySettings.from_env().mode == mode


@pytest.mark.parametrize(
    ("mode", "issuer"),
    [
        ("agentplane", ""),
        ("local", "https://auth.example/realms/r"),
        ("static", "https://auth.example/realms/r"),
    ],
)
def test_an_ambiguous_configuration_is_refused(
    monkeypatch: pytest.MonkeyPatch, mode: str, issuer: str
) -> None:
    """A mode that contradicts the environment is an error, not a guess."""
    from rhosocial.github_actions_tracker.config import IdentitySettings

    _clear_identity_env(monkeypatch)
    monkeypatch.setenv("GHAT_IDENTITY_MODE", mode)
    if issuer:
        monkeypatch.setenv("GHAT_OAUTH_ISSUER", issuer)

    with pytest.raises(ValueError):
        IdentitySettings.from_env()


def test_an_unknown_mode_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    from rhosocial.github_actions_tracker.config import IdentitySettings

    _clear_identity_env(monkeypatch)
    monkeypatch.setenv("GHAT_IDENTITY_MODE", "keycloakish")

    with pytest.raises(ValueError, match="not a registered identity system"):
        IdentitySettings.from_env()


def test_the_identity_database_defaults_to_the_application_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Coordinates fall back to the app DB, but the schema stays the identity's."""
    from rhosocial.github_actions_tracker.config import DatabaseSettings, IdentitySettings

    _clear_identity_env(monkeypatch)
    application = DatabaseSettings(
        host="db.example",
        port=5433,
        username="tracker",
        password="secret",
        database="tracker_db",
        sslmode="require",
        schema_name="ghat",
    )

    inherited = IdentitySettings.from_env().database_for(application)

    assert (inherited.host, inherited.port, inherited.database) == (
        "db.example",
        5433,
        "tracker_db",
    )
    assert inherited.schema_name == "public"

    monkeypatch.setenv("GHAT_IDENTITY_DB_HOST", "identity.example")
    monkeypatch.setenv("GHAT_IDENTITY_DB_SCHEMA", "identity")
    explicit = IdentitySettings.from_env().database_for(application)
    assert explicit.host == "identity.example"
    assert explicit.port == 5433
    assert explicit.schema_name == "identity"


def test_a_named_connection_and_coordinates_cannot_both_name_the_identity_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from rhosocial.github_actions_tracker.config import IdentitySettings

    _clear_identity_env(monkeypatch)
    monkeypatch.setenv("GHAT_IDENTITY_CONNECTION", "connections.user_dev")
    monkeypatch.setenv("GHAT_IDENTITY_DB_HOST", "identity.example")

    with pytest.raises(ValueError):
        IdentitySettings.from_env()


def test_the_identity_connection_pins_the_identity_schema() -> None:
    """The identity pool must not inherit the tracker's ``ghat`` search path."""
    from rhosocial.github_actions_tracker.config import (
        DatabaseSettings,
        IdentitySettings,
        Settings,
    )
    from rhosocial.github_actions_tracker.database import Database

    application = DatabaseSettings(schema_name="ghat")
    default = Database.identity_connection_config(
        Settings(database=application, identity=IdentitySettings())
    )
    assert default.options == {"timezone": "UTC"}

    explicit = Database.identity_connection_config(
        Settings(
            database=application,
            identity=IdentitySettings(db_schema="identity"),
        )
    )
    assert explicit.options == {"timezone": "UTC", "search_path": "identity,public"}
