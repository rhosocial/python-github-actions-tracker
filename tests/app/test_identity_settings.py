# tests/app/test_identity_settings.py
"""The canonical identity block, and the one release the aliases get.

Every application of this organisation publishes the same seven names, prefix
aside: ``_IDENTITY_SYSTEM``, ``_IDENTITY_OAUTH_ISSUER``,
``_IDENTITY_OAUTH_AUDIENCE``, ``_IDENTITY_OAUTH_JWKS_URI``,
``_IDENTITY_RESOURCE``, ``_PUBLIC_URL`` and ``_ACCESS_COOKIE``. This module
pins four things:

1. the canonical name wins over the deprecated alias it replaces, and an empty
   canonical value leaves the alias working (a deployment that still exports
   only the old spelling keeps running for one release);
2. the selector, the defaults and the three runtime modes fall out of that one
   object -- ``agentplane`` (OAuth), ``local`` with ``GHAT_API_KEY``, and
   ``local`` with no key (the unauthenticated development fallback);
3. in ``agentplane`` mode the static operator key is never consulted: not in
   the resolved block, and not on the MCP build path;
4. the web surface's ``RHOSOCIAL_ACCESS`` session is verified with the same
   block (and by the framework's verifier), not a second construction site.
"""

from __future__ import annotations

import ast
import logging
from pathlib import Path

import pytest

from rhosocial.github_actions_tracker.config import (
    ConfigurationError,
    IdentitySettings,
    IdentitySystem,
)

SRC = Path(__file__).resolve().parents[2] / "src" / "rhosocial" / "github_actions_tracker"
MCP_SERVER = SRC / "adapters" / "mcp" / "server.py"

ISSUER = "https://id.canonical.example/realms/rhosocial"
OLD_ISSUER = "https://id.deprecated.example/realms/rhosocial"
PUBLIC = "https://ci.canonical.example"
JWKS = ISSUER + IdentitySettings.JWKS_PATH

#: Every name the block reads. A test that varies the environment clears them
#: all first, so an ambient export cannot decide what the test sees.
IDENTITY_NAMES = (
    IdentitySettings.SYSTEM_ENV,
    IdentitySettings.ISSUER_ENV,
    IdentitySettings.AUDIENCE_ENV,
    IdentitySettings.JWKS_URI_ENV,
    IdentitySettings.RESOURCE_ENV,
    IdentitySettings.PUBLIC_URL_ENV,
    IdentitySettings.ACCESS_COOKIE_ENV,
    IdentitySettings.OPERATOR_KEY_ENV,
    *IdentitySettings.ISSUER_ALIASES,
    *IdentitySettings.AUDIENCE_ALIASES,
    *IdentitySettings.RESOURCE_ALIASES,
    *IdentitySettings.PUBLIC_URL_ALIASES,
)


@pytest.fixture(autouse=True)
def _no_ambient_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test from "the deployment configured nothing"."""
    for name in IDENTITY_NAMES:
        monkeypatch.delenv(name, raising=False)


def _env_names_in(path: Path) -> list[str]:
    """Every literal name passed to ``getenv`` / ``_csv_env`` in *path*."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if called not in ("getenv", "_csv_env"):
            continue
        first = node.args[0] if node.args else None
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            names.append(first.value)
    return names


def _layer_names(app: object) -> list[str]:
    """The wrapper chain between the ASGI entry point and the SDK app."""
    names: list[str] = []
    seen: set[int] = set()
    current: object | None = app
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        names.append(type(current).__name__)
        current = getattr(current, "_app", None)
    return names


# -- precedence ----------------------------------------------------------------


def test_canonical_names_win_over_the_deprecated_aliases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both spellings exported: the canonical one decides every field."""
    monkeypatch.setenv(IdentitySettings.SYSTEM_ENV, "agentplane")
    monkeypatch.setenv(IdentitySettings.ISSUER_ENV, ISSUER)
    monkeypatch.setenv(IdentitySettings.AUDIENCE_ENV, "ghat")
    monkeypatch.setenv(IdentitySettings.JWKS_URI_ENV, JWKS)
    monkeypatch.setenv(IdentitySettings.RESOURCE_ENV, PUBLIC + "/mcp")
    monkeypatch.setenv(IdentitySettings.PUBLIC_URL_ENV, PUBLIC)
    # The deprecated spellings name a different deployment on purpose.
    monkeypatch.setenv(IdentitySettings.ISSUER_ALIASES[0], OLD_ISSUER)
    monkeypatch.setenv(IdentitySettings.AUDIENCE_ALIASES[0], "old-audience")
    monkeypatch.setenv(IdentitySettings.RESOURCE_ALIASES[0], "https://old.example/mcp")
    monkeypatch.setenv(IdentitySettings.PUBLIC_URL_ALIASES[0], "https://old.example")
    monkeypatch.setenv(IdentitySettings.OPERATOR_KEY_ENV, "static-key")

    identity = IdentitySettings.from_env()

    assert identity.system is IdentitySystem.AGENTPLANE
    assert identity.issuer == ISSUER
    assert identity.audience == "ghat"
    assert identity.jwks_uri == JWKS
    assert identity.resource == PUBLIC + "/mcp"
    assert identity.public_url == PUBLIC


def test_aliases_still_resolve_the_same_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deployment that exports only the old spelling keeps working."""
    monkeypatch.setenv(IdentitySettings.ISSUER_ALIASES[0], OLD_ISSUER)
    monkeypatch.setenv(IdentitySettings.AUDIENCE_ALIASES[0], "ghat")
    monkeypatch.setenv(IdentitySettings.RESOURCE_ALIASES[0], "https://mcp.old.example/mcp")
    monkeypatch.setenv(IdentitySettings.PUBLIC_URL_ALIASES[0], "https://ci.old.example")

    identity = IdentitySettings.from_env()

    # An unset selector follows the credential that was configured: an issuer
    # means the deployment is already on the central authorization server.
    assert identity.system is IdentitySystem.AGENTPLANE
    assert identity.issuer == OLD_ISSUER
    assert identity.audience == "ghat"
    assert identity.jwks_uri == OLD_ISSUER + IdentitySettings.JWKS_PATH
    assert identity.resource == "https://mcp.old.example/mcp"
    assert identity.public_url == "https://ci.old.example"


def test_a_blank_canonical_value_leaves_the_alias_working(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty canonical export is "unset", not "the empty deployment"."""
    monkeypatch.setenv(IdentitySettings.ISSUER_ENV, "")
    monkeypatch.setenv(IdentitySettings.ISSUER_ALIASES[0], OLD_ISSUER)
    monkeypatch.setenv(IdentitySettings.PUBLIC_URL_ENV, "")
    monkeypatch.setenv(IdentitySettings.PUBLIC_URL_ALIASES[0], PUBLIC)

    identity = IdentitySettings.from_env()

    assert identity.issuer == OLD_ISSUER
    assert identity.public_url == PUBLIC
    assert identity.surface_resource == PUBLIC + IdentitySettings.MCP_PATH


def test_an_explicit_selector_beats_the_inference(monkeypatch: pytest.MonkeyPatch) -> None:
    """``local`` selected explicitly: an issuer in the environment is ignored."""
    monkeypatch.setenv(IdentitySettings.SYSTEM_ENV, "local")
    monkeypatch.setenv(IdentitySettings.ISSUER_ENV, ISSUER)
    monkeypatch.setenv(IdentitySettings.OPERATOR_KEY_ENV, "static-key")

    identity = IdentitySettings.from_env()

    assert identity.system is IdentitySystem.LOCAL
    assert identity.issuer == ""
    assert identity.uses_oauth is False
    assert identity.operator_key == "static-key"


# -- defaults and validation ---------------------------------------------------


def test_the_defaults_are_the_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    """No block at all: ``local`` mode, and the resource is ``<public>/mcp``."""
    monkeypatch.setenv(IdentitySettings.PUBLIC_URL_ENV, PUBLIC + "/")

    identity = IdentitySettings.from_env()

    assert identity.system is IdentitySystem.LOCAL
    assert identity.audience == IdentitySettings.DEFAULT_AUDIENCE
    assert identity.public_url == PUBLIC
    assert identity.surface_resource == PUBLIC + IdentitySettings.MCP_PATH


def test_the_jwks_uri_defaults_to_the_keycloak_layout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(IdentitySettings.SYSTEM_ENV, "agentplane")
    monkeypatch.setenv(IdentitySettings.ISSUER_ENV, ISSUER + "/")
    monkeypatch.setenv(IdentitySettings.RESOURCE_ENV, PUBLIC + "/mcp")

    identity = IdentitySettings.from_env()

    assert identity.issuer == ISSUER
    assert identity.jwks_uri == ISSUER + IdentitySettings.JWKS_PATH


def test_an_unknown_identity_system_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(IdentitySettings.SYSTEM_ENV, "keycloak")

    with pytest.raises(ConfigurationError, match="not a registered identity system"):
        IdentitySettings.from_env()


def test_agentplane_without_an_issuer_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(IdentitySettings.SYSTEM_ENV, "agentplane")

    with pytest.raises(ConfigurationError, match=IdentitySettings.ISSUER_ENV):
        IdentitySettings.from_env()


def test_agentplane_without_a_resource_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(IdentitySettings.SYSTEM_ENV, "agentplane")
    monkeypatch.setenv(IdentitySettings.ISSUER_ENV, ISSUER)

    with pytest.raises(ConfigurationError, match=IdentitySettings.RESOURCE_ENV):
        IdentitySettings.from_env()


# -- agentplane mode never reads the static key --------------------------------


def test_agentplane_mode_resolves_no_operator_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(IdentitySettings.SYSTEM_ENV, "agentplane")
    monkeypatch.setenv(IdentitySettings.ISSUER_ENV, ISSUER)
    monkeypatch.setenv(IdentitySettings.PUBLIC_URL_ENV, PUBLIC)
    monkeypatch.setenv(IdentitySettings.OPERATOR_KEY_ENV, "static-key")

    identity = IdentitySettings.from_env()

    assert identity.uses_oauth is True
    assert identity.operator_key == ""


def test_agentplane_mode_builds_the_oauth_stack_and_never_the_static_source(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The MCP build path compares no static key and installs the OAuth stack."""
    from rhosocial.github_actions_tracker.adapters.mcp import auth as static_auth
    from rhosocial.github_actions_tracker.adapters.mcp.server import create_mcp_app

    monkeypatch.setenv(IdentitySettings.SYSTEM_ENV, "agentplane")
    monkeypatch.setenv(IdentitySettings.ISSUER_ENV, ISSUER)
    monkeypatch.setenv(IdentitySettings.PUBLIC_URL_ENV, PUBLIC)
    monkeypatch.setenv(IdentitySettings.OPERATOR_KEY_ENV, "static-key")

    class _NeverConsulted:
        """The static source must not even be constructed in OAuth mode."""

        def __init__(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("the static key was consulted in agentplane mode")

    monkeypatch.setattr(static_auth, "StaticBearerCredentialSource", _NeverConsulted)

    with caplog.at_level(logging.WARNING):
        app = create_mcp_app(backchannel=False)

    # A static-bearer deployment installs this early check; OAuth mode does not,
    # because the SDK verifies the token and this layer must not second-guess it.
    assert getattr(app, "_verify_bearer", None) is None
    assert "ResourceEndpoints" in _layer_names(app)
    assert "MCP bearer verification is disabled" not in caplog.text


def test_the_mcp_server_reads_no_identity_name_itself() -> None:
    """Identity names are resolved in :mod:`config`, not in a second place."""
    read_here = _env_names_in(MCP_SERVER)
    identity_names = set(IDENTITY_NAMES)

    assert not identity_names & set(
        read_here
    ), "adapters/mcp/server.py must not resolve the identity block itself:\n" + "\n".join(
        sorted(identity_names & set(read_here))
    )
    # What it may still read are the documented transport overrides.
    assert set(read_here) <= {
        "GHAT_MCP_ALLOWED_HOSTS",
        "GHAT_MCP_ALLOWED_ORIGINS",
        "GHAT_MCP_PORT",
    }


# -- the web surface -----------------------------------------------------------


def test_the_web_session_verifies_with_the_same_identity_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``RHOSOCIAL_ACCESS`` is checked by the framework verifier, same block."""
    from rhosocial.github_actions_tracker.adapters.cli.commands.serve import _web_identity
    from rhosocial.github_actions_tracker.adapters.web.session import (
        DEFAULT_SESSION_COOKIE,
    )

    monkeypatch.setenv(IdentitySettings.SYSTEM_ENV, "agentplane")
    monkeypatch.setenv(IdentitySettings.ISSUER_ENV, ISSUER)
    monkeypatch.setenv(IdentitySettings.PUBLIC_URL_ENV, PUBLIC)

    session = _web_identity()

    assert session is not None
    assert session.cookie_name == DEFAULT_SESSION_COOKIE
    config = session.resolver.config
    assert config.issuer == ISSUER
    assert config.audience == IdentitySettings.DEFAULT_AUDIENCE
    assert config.resolved_jwks_uri == ISSUER + IdentitySettings.JWKS_PATH


def test_the_web_session_is_anonymous_outside_agentplane(monkeypatch: pytest.MonkeyPatch) -> None:
    from rhosocial.github_actions_tracker.adapters.cli.commands.serve import _web_identity

    monkeypatch.setenv(IdentitySettings.OPERATOR_KEY_ENV, "static-key")

    assert _web_identity() is None


def test_the_default_access_cookie_is_the_one_the_user_app_sets() -> None:
    """No configuration: ``RHOSOCIAL_ACCESS``, the name the user app publishes."""
    from rhosocial.github_actions_tracker.adapters.web.session import (
        DEFAULT_SESSION_COOKIE,
    )

    assert IdentitySettings().access_cookie == "RHOSOCIAL_ACCESS"
    # One value, two definitions: the block and the adapter must agree.
    assert IdentitySettings().access_cookie == DEFAULT_SESSION_COOKIE


def test_the_access_cookie_name_is_read_from_the_identity_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``GHAT_ACCESS_COOKIE`` reaches ``WebSessionIdentity``, not a literal."""
    from rhosocial.github_actions_tracker.adapters.cli.commands.serve import _web_identity

    monkeypatch.setenv(IdentitySettings.SYSTEM_ENV, "agentplane")
    monkeypatch.setenv(IdentitySettings.ISSUER_ENV, ISSUER)
    monkeypatch.setenv(IdentitySettings.PUBLIC_URL_ENV, PUBLIC)
    monkeypatch.setenv(IdentitySettings.ACCESS_COOKIE_ENV, "ghat_access")

    session = _web_identity()

    assert session is not None
    assert session.cookie_name == "ghat_access"
