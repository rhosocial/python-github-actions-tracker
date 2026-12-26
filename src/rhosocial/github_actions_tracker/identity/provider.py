# src/rhosocial/github_actions_tracker/identity/provider.py
"""Assemble the framework's identity provider for this deployment.

The interface and the two deployment shapes live in
``rhosocial.agentplane.security.providers``. What this module owns is the
application's half: the browser adapter of the selected mode (the standalone
login form or the console's shared Keycloak cookie), the verifier the process
already shares, the directory, and the evidence thresholds. None of it names
the console package, and swapping the mode changes the injected parts, not the
surfaces.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from rhosocial.agentplane import ActionContext
from rhosocial.agentplane.security.providers import (
    ConsoleIdentityProvider,
    IdentityProvider,
    LocalIdentityProvider,
)


def _step_up_check(settings: Any, *, login_url: str) -> Callable[[Any], Any]:
    """The framework's step-up check, bound to this deployment's coordinates.

    It reads the verified token's ``auth_time`` / ``acr``; the standalone
    session carries its sign-in instant in the same claim, so one check serves
    both identity systems. A stale local session is sent back to the login
    page to sign in again rather than refused forever.
    """
    from ..agentplane_app import require_step_up

    check = require_step_up(step_up=settings.step_up, login_url=login_url)

    async def evidence(principal: Any) -> None:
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

    One deployment runs one identity system; the other half is absent
    (``None``), not a fallback. The caller supplies the objects the rest of the
    process already shares, so a browser page and a bearer token are verified by
    the same account source.
    """
    if settings.identity.uses_local_identity:
        return _local_provider(
            settings,
            local_identity=local_identity,
            directory=directory,
        )
    return _console_provider(
        settings,
        identity_verifier=identity_verifier,
        directory=directory,
    )


def _local_provider(settings: Any, *, local_identity: Any, directory: Any) -> IdentityProvider:
    """The standalone suite: signed session, opaque tokens, session age."""
    from ..adapters.web.local_login import LocalWebLogin

    local = local_identity
    login = None
    if local is not None:
        try:
            login = LocalWebLogin(local=local, settings=settings)
        except (AttributeError, ImportError):
            # A test may hand in an identity facade without the session half,
            # and a deployment may select ``local`` before the optional
            # ``rhosocial-user`` library is installed. The provider still
            # verifies credentials; it simply has no browser surface to mount.
            login = None
    login_path = login.login_path if login is not None else ""
    return LocalIdentityProvider(
        browser=(login.resolve if login is not None else None),
        credential=local,
        directory=directory,
        evidence=_step_up_check(settings, login_url=login_path),
        login_surface=login,
        login_path=login_path,
    )


def _console_provider(settings: Any, *, identity_verifier: Any, directory: Any) -> IdentityProvider:
    """The console suite: the shared Keycloak cookie and the JWKS verifier."""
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
    return ConsoleIdentityProvider(
        browser=browser,
        credential=verifier,
        directory=directory,
        evidence=_step_up_check(settings, login_url=settings.service.login_url),
        login_path=settings.service.login_url,
    )


__all__ = ["build_identity_provider"]
