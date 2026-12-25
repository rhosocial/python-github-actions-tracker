# src/rhosocial/github_actions_tracker/identity/provider.py
"""The identity provider: one interface, two complete implementations.

The web surface asks the provider three questions and never branches on the
deployment mode: *who is this browser request*, *who is this bearer token*,
*what evidence do we have for a sensitive action*. The provider answers them
with the deployment's identity system -- the standalone store or the console's
Keycloak session -- and the application supplies the four injection points the
provider cannot know: the directory mapping, the scope table, the evidence
thresholds and the actions the pages may reach.

Written in the shape the framework will own: nothing here names this
application's domain objects, and nothing imports the console package.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from rhosocial.agentplane import ActionContext, Principal

from ..authorization.identity import identity_key


class IdentityProvider:
    """The deployment's identity: browser, credential, user row, evidence.

    Args:
        browser: Async ``request -> Principal | None``.
        credential: The object a credential surface verifies tokens with; it
            exposes ``verify_token(token)`` (the SDK's shape). The web surface
            does not use it, REST and MCP do -- one object for one JWKS cache or
            one token table.
        directory: Resolves ``(issuer, subject)`` to this application's user row.
        evidence: Async ``principal -> None`` that raises the framework's
            reauthentication refusal when a sensitive action needs fresher proof.
        login_surface: A mountable sign-in router when this deployment owns the
            sign-in (standalone), else ``None``.
        login_path: Where anonymous browsers are sent; empty when another
            application owns the sign-in.
    """

    def __init__(
        self,
        *,
        browser: Callable[[Any], Any] | None,
        credential: Any,
        directory: Any,
        evidence: Callable[[Principal], Any],
        login_surface: Any | None = None,
        login_path: str = "",
    ) -> None:
        self._browser = browser
        self._credential = credential
        self._directory = directory
        self._evidence = evidence
        self.login_surface = login_surface
        self.login_path = login_path

    # -- the three questions ---------------------------------------------------

    async def authenticate_browser(self, request: Any) -> Principal | None:
        """Resolve the browser's session, or ``None``."""
        if self._browser is None:
            return None
        return await self._browser(request)

    @property
    def credential_verifier(self) -> Any:
        """The verifier REST and MCP hand tokens to (the SDK's shape)."""
        return self._credential

    async def resolve_user(self, principal: Principal) -> Any | None:
        """The application's user row for this principal, or ``None``."""
        key = identity_key(principal)
        if key is None or self._directory is None:
            return None
        return await self._directory.resolve(key.issuer, key.subject)

    async def evidence(self, principal: Principal) -> None:
        """Refuse a sensitive action without recent enough authentication."""
        await self._evidence(principal)


def _step_up_check(settings: Any, *, login_url: str) -> Callable[[Principal], Any]:
    """The framework's step-up check, bound to this deployment's coordinates.

    It reads the verified token's ``auth_time`` / ``acr``; the standalone
    session carries its sign-in instant in the same claim, so one check serves
    both identity systems.
    """
    from ..agentplane_app import require_step_up

    check = require_step_up(step_up=settings.step_up, login_url=login_url)

    async def evidence(principal: Principal) -> None:
        await check(ActionContext(identity=principal))

    return evidence


def build_identity_provider(
    settings: Any,
    *,
    identity_verifier: Any = None,
    local_identity: Any = None,
    directory: Any = None,
) -> IdentityProvider:
    """Assemble the provider the identity block selected.

    One deployment runs one identity system; the other half is simply absent
    (``None``), not a fallback. The caller supplies the objects the rest of the
    process already shares, so a browser page and a bearer token are verified by
    the same account source.
    """
    if settings.identity.uses_local_identity:
        from ..adapters.web.local_login import LocalWebLogin

        local = local_identity
        login = None
        if local is not None:
            try:
                login = LocalWebLogin(local=local, settings=settings)
            except AttributeError:
                # A test (or a script) may hand in an identity facade without
                # the session half. The provider still verifies credentials; it
                # simply has no browser surface to mount.
                login = None
        evidence = _step_up_check(
            settings, login_url=(login.login_path if login is not None else "")
        )
        return IdentityProvider(
            browser=(login.resolve if login is not None else None),
            credential=local,
            directory=directory,
            evidence=evidence,
            login_surface=login,
            login_path=(login.login_path if login is not None else ""),
        )

    from rhosocial.agentplane.security.keycloak import AsyncKeycloakResolver, KeycloakConfig

    from ..adapters.web.session import WebSessionIdentity
    from ..authorization import IdentityVerifier

    verifier = identity_verifier or IdentityVerifier.from_identity(settings.identity)
    browser = None
    if settings.identity.uses_oauth:
        browser = WebSessionIdentity(
            AsyncKeycloakResolver(
                KeycloakConfig(
                    issuer=settings.identity.issuer,
                    audience=settings.identity.audience,
                    jwks_uri=settings.identity.jwks_uri,
                )
            ),
            cookie_name=settings.identity.access_cookie,
        )
    evidence = _step_up_check(settings, login_url=settings.service.login_url)
    return IdentityProvider(
        browser=browser,
        credential=verifier,
        directory=directory,
        evidence=evidence,
        login_path=settings.service.login_url,
    )


__all__ = ["IdentityProvider", "build_identity_provider"]
