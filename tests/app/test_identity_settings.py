# tests/app/test_identity_settings.py
"""The canonical identity block, and the two systems it can select.

Every application of this organisation publishes the same names, prefix aside:
``_IDENTITY_SYSTEM``, ``_IDENTITY_OAUTH_ISSUER``, ``_IDENTITY_OAUTH_AUDIENCE``,
``_IDENTITY_OAUTH_JWKS_URI``, ``_IDENTITY_RESOURCE``, ``_PUBLIC_URL`` and
``_ACCESS_COOKIE``. This module pins four things:

1. the canonical name wins over the deprecated alias it replaces, and an empty
   canonical value leaves the alias working (a deployment that still exports
   only the old spelling keeps running for one release);
2. the selector and the defaults fall out of that one object -- ``agentplane``
   (the console JWT) and ``local`` (the standalone identity);
3. ``agentplane`` mode never constructs the standalone identity, even when the
   process still exports its session secret;
4. the web surface's ``RHOSOCIAL_ACCESS`` session is verified with the same
   block (and by the framework's verifier), not a second construction site.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from rhosocial.agentplane.security.providers import (
    ConsoleIdentityProvider,
    LocalIdentityProvider,
)

from rhosocial.github_actions_tracker.config import (
    Brand,
    ConfigurationError,
    IdentitySettings,
    IdentitySystem,
    LocalIdentitySettings,
)

SRC = Path(__file__).resolve().parents[2] / "src" / "rhosocial" / "github_actions_tracker"
MCP_SERVER = SRC / "adapters" / "mcp" / "server.py"

ISSUER = "https://id.canonical.example/realms/rhosocial"
OLD_ISSUER = "https://id.deprecated.example/realms/rhosocial"
PUBLIC = "https://ci.canonical.example"
JWKS = ISSUER + IdentitySettings.JWKS_PATH

#: The names the block owns, as the brand *default* spells them. The block
#: itself composes them from ``APP_BRAND`` at read time; a test that varies the
#: environment clears these first, so an ambient export cannot decide what the
#: test sees.
DEFAULT_BRAND = Brand()
IDENTITY_FIELDS = (
    IdentitySettings.SYSTEM_FIELD,
    IdentitySettings.ISSUER_FIELD,
    IdentitySettings.AUDIENCE_FIELD,
    IdentitySettings.JWKS_URI_FIELD,
    IdentitySettings.RESOURCE_FIELD,
    IdentitySettings.PUBLIC_URL_FIELD,
    IdentitySettings.ACCESS_COOKIE_FIELD,
)
IDENTITY_NAMES = tuple(name for field in IDENTITY_FIELDS for name in DEFAULT_BRAND.names(field)) + (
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
    # The brand is deployment-wide: with it unset, every name above is the
    # canonical one the block reads.
    monkeypatch.delenv(Brand.ENV, raising=False)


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
    monkeypatch.setenv(LocalIdentitySettings.SESSION_SECRET_ENV, "static-key")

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

    identity = IdentitySettings.from_env()

    assert identity.system is IdentitySystem.LOCAL
    assert identity.issuer == ""
    assert identity.uses_oauth is False
    assert identity.uses_local_identity is True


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


# -- agentplane mode never constructs the standalone identity ------------------


def test_agentplane_mode_ignores_a_local_session_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One selector, one system: a leftover secret is not a local identity."""
    monkeypatch.setenv(IdentitySettings.SYSTEM_ENV, "agentplane")
    monkeypatch.setenv(IdentitySettings.ISSUER_ENV, ISSUER)
    monkeypatch.setenv(IdentitySettings.PUBLIC_URL_ENV, PUBLIC)
    monkeypatch.setenv(LocalIdentitySettings.SESSION_SECRET_ENV, "left-over-secret")

    identity = IdentitySettings.from_env()

    assert identity.uses_oauth is True
    assert identity.uses_local_identity is False


def test_agentplane_mode_builds_the_oauth_stack_and_never_the_standalone_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The MCP build path installs the OAuth stack and constructs no local one."""
    from rhosocial.github_actions_tracker.adapters.mcp.server import create_mcp_app
    from rhosocial.github_actions_tracker.authorization import LocalIdentity

    monkeypatch.setenv(IdentitySettings.SYSTEM_ENV, "agentplane")
    monkeypatch.setenv(IdentitySettings.ISSUER_ENV, ISSUER)
    monkeypatch.setenv(IdentitySettings.PUBLIC_URL_ENV, PUBLIC)
    monkeypatch.setenv(LocalIdentitySettings.SESSION_SECRET_ENV, "left-over-secret")

    class _NeverConstructed:
        @classmethod
        def from_settings(cls, *args: object, **kwargs: object) -> object:
            raise AssertionError("agentplane mode constructed the standalone identity")

    monkeypatch.setattr(LocalIdentity, "from_settings", _NeverConstructed.from_settings)

    app = create_mcp_app(backchannel=False)

    assert "ResourceEndpoints" in _layer_names(app)
    assert getattr(app, "_local_identity", None) is None


def test_the_mcp_server_reads_no_identity_name_itself() -> None:
    """Identity names are resolved in :mod:`config`, not in a second place.

    The transport overrides it used to read (``MCP_ALLOWED_HOSTS`` /
    ``MCP_ALLOWED_ORIGINS`` / ``MCP_PORT``) are settings fields too now, so the
    adapter composes no name and reads no environment variable of its own.
    """
    read_here = _env_names_in(MCP_SERVER)

    assert read_here == [], (
        "adapters/mcp/server.py must not resolve the identity block or a "
        "transport override itself:\n" + "\n".join(sorted(read_here))
    )


# -- the web surface -----------------------------------------------------------


def test_the_web_session_verifies_with_the_same_identity_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``RHOSOCIAL_ACCESS`` is checked by the framework verifier, same block."""
    from rhosocial.github_actions_tracker.adapters.cli.commands.serve import _web_identity

    monkeypatch.setenv(IdentitySettings.SYSTEM_ENV, "agentplane")
    monkeypatch.setenv(IdentitySettings.ISSUER_ENV, ISSUER)
    monkeypatch.setenv(IdentitySettings.PUBLIC_URL_ENV, PUBLIC)

    session = _web_identity()

    assert session is not None
    assert session.cookie_name == IdentitySettings().access_cookie
    config = session.resolver.config
    assert config.issuer == ISSUER
    assert config.audience == IdentitySettings.DEFAULT_AUDIENCE
    assert config.resolved_jwks_uri == ISSUER + IdentitySettings.JWKS_PATH


def test_the_web_session_is_anonymous_outside_agentplane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from rhosocial.github_actions_tracker.adapters.cli.commands.serve import _web_identity

    monkeypatch.setenv(IdentitySettings.SYSTEM_ENV, "local")

    assert _web_identity() is None


def test_the_default_access_cookie_is_the_one_the_user_app_sets() -> None:
    """No configuration: ``RHOSOCIAL_ACCESS``, the name the user app publishes.

    One definition only: the block owns the name, and the browser adapter takes
    it as a required argument instead of repeating the literal.
    """
    assert IdentitySettings().access_cookie == "RHOSOCIAL_ACCESS"
    assert IdentitySettings().access_cookie == IdentitySettings.DEFAULT_ACCESS_COOKIE


def test_the_access_cookie_name_is_read_from_the_identity_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``<BRAND>_GHAT_ACCESS_COOKIE`` reaches ``WebSessionIdentity``, not a literal."""
    from rhosocial.github_actions_tracker.adapters.cli.commands.serve import _web_identity

    monkeypatch.setenv(IdentitySettings.SYSTEM_ENV, "agentplane")
    monkeypatch.setenv(IdentitySettings.ISSUER_ENV, ISSUER)
    monkeypatch.setenv(IdentitySettings.PUBLIC_URL_ENV, PUBLIC)
    monkeypatch.setenv(IdentitySettings.ACCESS_COOKIE_ENV, "ghat_access")

    session = _web_identity()

    assert session is not None
    assert session.cookie_name == "ghat_access"


# -- the brand segment ---------------------------------------------------------


def test_a_brand_composes_the_access_cookie_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """``APP_BRAND=ACME`` reads ``ACME_GHAT_ACCESS_COOKIE``, nothing else."""
    monkeypatch.setenv(Brand.ENV, "ACME")
    monkeypatch.setenv("ACME_GHAT_ACCESS_COOKIE", "acme_access")

    identity = IdentitySettings.from_env()

    assert identity.access_cookie == "acme_access"


def test_the_pre_brand_access_cookie_is_still_an_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One release: the composed name wins, the old spelling still answers."""
    monkeypatch.setenv(Brand.ENV, "ACME")
    monkeypatch.delenv("ACME_GHAT_ACCESS_COOKIE", raising=False)
    monkeypatch.setenv("GHAT_ACCESS_COOKIE", "legacy_access")

    assert IdentitySettings.from_env().access_cookie == "legacy_access"

    monkeypatch.setenv("ACME_GHAT_ACCESS_COOKIE", "acme_access")

    assert IdentitySettings.from_env().access_cookie == "acme_access"


def test_the_default_cookie_name_does_not_follow_the_brand(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cookie name is a value every service shares, brand or no brand.

    The user app and the console set ``RHOSOCIAL_ACCESS``; a branded tracker
    that defaulted to ``ACME_ACCESS`` would read a cookie nobody writes.
    """
    monkeypatch.setenv(Brand.ENV, "ACME")
    monkeypatch.delenv("ACME_GHAT_ACCESS_COOKIE", raising=False)
    monkeypatch.delenv("GHAT_ACCESS_COOKIE", raising=False)

    assert IdentitySettings().access_cookie == "RHOSOCIAL_ACCESS"
    assert IdentitySettings().access_cookie == IdentitySettings.DEFAULT_ACCESS_COOKIE

    # The brand changes the variable that overrides the name, not the name.
    monkeypatch.setenv("ACME_GHAT_ACCESS_COOKIE", "acme_access")

    assert IdentitySettings.from_env().access_cookie == "acme_access"


# -- one verifier, two bearer surfaces -----------------------------------------


def test_the_container_owns_one_verifier_shared_by_rest_and_mcp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """REST and MCP accept the console token through the *same* verifier object.

    Two instances would mean two JWKS caches: a signing key the issuer rotated
    would be trusted by one surface and refused by the other until its cache
    aged out, and the two could drift on issuer or audience without any test
    noticing.
    """
    import rhosocial.agentplane.shell.mcp as mcp_shell

    from rhosocial.github_actions_tracker.adapters.mcp.server import create_mcp_app
    from rhosocial.github_actions_tracker.adapters.rest.app import create_app
    from rhosocial.github_actions_tracker.adapters.rest.middleware.auth import (
        RestAuthMiddleware,
    )
    from rhosocial.github_actions_tracker.authorization import IdentityVerifier
    from rhosocial.github_actions_tracker.config import get_settings
    from rhosocial.github_actions_tracker.container import Container

    monkeypatch.setenv(IdentitySettings.SYSTEM_ENV, "agentplane")
    monkeypatch.setenv(IdentitySettings.ISSUER_ENV, ISSUER)
    monkeypatch.setenv(IdentitySettings.PUBLIC_URL_ENV, PUBLIC)
    get_settings.cache_clear()
    settings = get_settings()

    assert IdentityVerifier.from_identity(settings.identity) is not None
    container = Container.build(settings=settings)
    verifier = container.identity_verifier
    assert verifier is not None, "agentplane mode must build the verifier at the root"
    assert verifier.issuer == ISSUER
    assert verifier.audience == (IdentitySettings.DEFAULT_AUDIENCE,)
    provider = container.identity_provider
    assert isinstance(provider, ConsoleIdentityProvider)
    assert provider.credential_verifier is verifier, "the provider wraps the same verifier"
    assert provider.login_surface is None, "the user app owns the sign-in"

    rest = create_app(container)
    composed = [item for item in rest.user_middleware if item.cls is RestAuthMiddleware]
    assert composed, "the REST listener assembles the authentication middleware"
    assert composed[0].kwargs["verifier"] is verifier

    captured: dict[str, object] = {}

    def fake_build(server, *, config, verifier, **kwargs):  # noqa: ANN001, ANN202
        del server, config, kwargs
        captured["verifier"] = verifier
        return object()

    monkeypatch.setattr(mcp_shell, "build_mcp_app", fake_build)
    create_mcp_app(container=container, backchannel=False)

    assert captured["verifier"] is verifier


def test_local_mode_builds_no_console_verifier_at_all(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One identity system: ``local`` has no JWKS cache to share."""
    pytest.importorskip("rhosocial.user.models.identity.models")
    from rhosocial.github_actions_tracker.config import get_settings
    from rhosocial.github_actions_tracker.container import Container

    monkeypatch.setenv(LocalIdentitySettings.SESSION_SECRET_ENV, "local-secret")
    get_settings.cache_clear()
    settings = get_settings()

    assert settings.identity.uses_oauth is False
    assert settings.identity.uses_local_identity is True
    container = Container.build(settings=settings)
    assert container.identity_verifier is None
    assert container.local_identity is not None
    provider = container.identity_provider
    assert isinstance(provider, LocalIdentityProvider)
    assert provider.credential_verifier is container.local_identity
    assert provider.login_surface is not None, "standalone owns its sign-in page"
    assert provider.login_path == "/auth/login"


def test_local_mode_without_a_session_secret_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A local deployment that cannot sign anyone in does not serve.

    There is no static key and no open endpoint to fall back to, so assembly is
    the moment to refuse rather than the first request.
    """
    from rhosocial.github_actions_tracker.authorization import LocalIdentity
    from rhosocial.github_actions_tracker.config import ConfigurationError

    monkeypatch.setenv(IdentitySettings.SYSTEM_ENV, "local")
    monkeypatch.delenv(LocalIdentitySettings.SESSION_SECRET_ENV, raising=False)

    from rhosocial.github_actions_tracker.config import Settings

    configured_without_secret = Settings(
        identity=IdentitySettings(system=IdentitySystem.LOCAL),
        local_identity=LocalIdentitySettings(),
    )
    with pytest.raises(ConfigurationError, match=LocalIdentitySettings.SESSION_SECRET_ENV):
        LocalIdentity.from_settings(configured_without_secret)
