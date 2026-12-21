# src/rhosocial/github_actions_tracker/adapters/web/session.py
"""Turn a browser request's session into a Principal.

Login is deliberately not here. Keycloak runs the authorization-code flow
through the user-facing application (python-user's app) or an OIDC proxy, and
what reaches this service is a short-lived JWT in an HttpOnly session cookie.
This adapter only reads the credential -- the cookie, or an
``Authorization: Bearer`` header for a deployment that fronts the pages with a
proxy -- and hands it to the injected resolver, which verifies it locally
against a cached JWKS. The request path never calls the issuer.

Failure is ordinary: no cookie, an expired token, a wrong audience or a wrong
issuer all resolve to ``None``, and the page treats the visitor as anonymous.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol

from rhosocial.agentplane.security.async_ import AsyncPrincipalResolver
from rhosocial.agentplane.security.base import Principal

#: The cookie the user-facing app sets with the Keycloak access token. It is
#: deliberately not the app's own HMAC session cookie: this service is a
#: resource server and must verify a token it can check locally.
DEFAULT_SESSION_COOKIE = "RHOSOCIAL_ACCESS"


class BrowserRequest(Protocol):
    """The part of a request this adapter reads (FastAPI's Request has both)."""

    @property
    def headers(self) -> Mapping[str, str]: ...

    @property
    def cookies(self) -> Mapping[str, str]: ...


class WebSessionIdentity:
    """An async ``request -> Principal | None`` for the web adapter's pages."""

    def __init__(
        self,
        resolver: AsyncPrincipalResolver,
        *,
        cookie_name: str = DEFAULT_SESSION_COOKIE,
        accept_bearer: bool = True,
    ) -> None:
        self._resolver = resolver
        self._cookie_name = cookie_name
        #: Whether an ``Authorization: Bearer`` header is also a credential.
        #: True for the OAuth cookie (a proxy may forward the JWT), false for a
        #: local browser session -- its resolver only understands the cookie,
        #: and handing it an access token would just be a failed lookup.
        self._accept_bearer = accept_bearer

    @property
    def cookie_name(self) -> str:
        """The cookie this adapter reads."""
        return self._cookie_name

    async def __call__(self, request: BrowserRequest) -> Principal | None:
        """Resolve the request's session, or ``None`` when it has none."""
        return await self._resolver.resolve(self.credential(request))

    def credential(self, request: BrowserRequest) -> str | None:
        """The bearer token the request carries, from header or cookie.

        The header wins: an explicit bearer is a deliberate act (a CLI or a
        proxy), while the cookie is whatever the browser happened to hold. In
        local session mode the header is not consulted at all -- see
        ``accept_bearer``.
        """
        if self._accept_bearer:
            header = str(request.headers.get("authorization", "") or "")
            scheme, _, value = header.partition(" ")
            if scheme.lower() == "bearer" and value.strip():
                return value.strip()
        return request.cookies.get(self._cookie_name)


__all__ = ["DEFAULT_SESSION_COOKIE", "WebSessionIdentity"]
