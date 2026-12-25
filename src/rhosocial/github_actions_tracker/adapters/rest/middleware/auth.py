# src/rhosocial/github_actions_tracker/adapters/rest/middleware/auth.py
"""REST authentication: one credential per identity mode, decided once.

Two credentials can open this listener, and the deployment's identity block
(:class:`~rhosocial.github_actions_tracker.config.IdentitySettings`) selects
which one -- never a request:

``agentplane`` (the console deployment)
    The same short-lived JWT the MCP surface accepts, verified by the **same
    verifier object** the composition root built: the issuer is compared exactly,
    ``aud`` is the configured api id (``ghat``), the signature is checked against
    the issuer's published JWKS through a cached fetch, and the request path never
    calls the issuer.

``local`` (the standalone deployment)
    An opaque local token from ``local_tokens``, resolved by the container's one
    ``AsyncLocalTokenVerifier``: the digest is looked up, the row's expiry and
    revocation are checked, and the account row is re-read, so a disabled profile
    or a bumped ``session_epoch`` refuses the token. A token that is valid but
    lacks the route's scope is a 403. There is no static key and no open
    endpoint: a caller with no credential is a 401.

What this layer adds to either answer is only the routing of the question:
which paths need a credential, which are exempt, and which scope a route needs
(:mod:`.rest.scopes`, the same vocabulary MCP enforces). Webhook deliveries
bypass both -- they are third-party callbacks verified by HMAC -- and the probes
are exempt because a 401 on ``/livez`` reads as an outage.

The check is memory (or a cached key set), so it runs before any controller and
before a connection is taken: a request that cannot be authenticated leaves the
database untouched.

The resolved principal is published on ``request.state.principal`` -- the seam
the browser adapter uses -- and the routes act on it through
:class:`~rhosocial.github_actions_tracker.adapters.rest.identity.RequestIdentity`.
An identity is never an argument to a controller.

The middleware answers with ``JSONResponse`` instead of raising ``HTTPException``:
under ``BaseHTTPMiddleware`` a raised exception escapes the exception-handler
chain and surfaces as a 500, so the status code is produced directly.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import Request
from rhosocial.agentplane import (
    PRM_PATH,
    ServiceConfig,
    Unauthenticated,
    protected_resource_metadata,
    protected_resource_metadata_url,
    resource_metadata_challenge,
    scope_challenge,
)
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, Response

from ...mcp.scopes import SCOPES, TOOL_SCOPES
from ..scopes import RESTScopes

logger = logging.getLogger(__name__)

__all__ = ["RestAuthMiddleware"]


class RestAuthMiddleware(BaseHTTPMiddleware):
    """Authenticate the REST listener in the identity mode the deployment chose.

    Args:
        identity: The canonical identity block the listener was assembled with.
            It decides the mode, so this layer reads no environment variable of
            its own.
        verifier: The console-token verifier under ``agentplane``. A container
            built later (the lifespan path) publishes its verifier instead, and
            that one is preferred.
        local: The standalone identity under ``local``: one account source and
            the shared opaque-token verifier. It is required in that mode -- a
            listener with neither is refused rather than served open.
    """

    #: Probes, unauthenticated by necessity: an orchestrator holds no credential,
    #: and a 401 on a probe path reads as "the service is down".
    HEALTH_PATHS = frozenset({"/health", "/healthz", "/livez", "/readyz"})

    def __init__(
        self,
        app: object,
        *,
        identity: Any,
        verifier: Any = None,
        local: Any = None,
    ) -> None:
        super().__init__(app)  # type: ignore[arg-type]
        self._identity = identity
        self._verifier = verifier
        #: The standalone identity of a ``local`` deployment. Its presence -- not
        #: a second flag -- selects the local-token branch.
        self._local = local
        #: Which credential this listener answers with. A deployment selects one
        #: identity system, so this is not a per-request decision either.
        self._console = bool(getattr(identity, "uses_oauth", False))
        self._config = self._scope_config() if self._console else None

    def _scope_config(self) -> Any:
        """This surface's RFC 9728 description, from existing settings only.

        The resource is the deployment's own name (``PUBLIC_URL``) when it has
        one, else the MCP resource the identity block already requires. The
        scope vocabulary is the shared one, so the discovery document advertises
        exactly the names the enforcement below checks.
        """
        resource = getattr(self._identity, "public_url", "") or self._identity.surface_resource
        return ServiceConfig(resource=resource, scopes=SCOPES, tool_scopes=TOOL_SCOPES)

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        """Process the request through the middleware."""
        # Webhook deliveries use GitHub's signature verification, not a bearer.
        if request.url.path.startswith("/webhooks/"):
            return await call_next(request)

        # Health check endpoints require no authentication.
        if request.url.path in self.HEALTH_PATHS:
            return await call_next(request)

        # The webhook listener serves one third-party route, verified by HMAC.
        # Any other path is not a path it serves, and the router answers 404;
        # checking a bearer there would only replace that 404 with an identity
        # error about a request this listener was never meant to answer.
        if getattr(request.app.state, "surface", "") == "webhook":
            return await call_next(request)

        if self._console:
            return await self._dispatch_console(request, call_next)

        # RFC 9728 discovery is anonymous by construction. A self-issuing
        # deployment publishes no document, so the honest answer is 404 -- and
        # it must not be a 401, which would only send a client to the document
        # that answers 404. The console deployment publishes one, above.
        if request.method == "GET" and request.url.path.startswith(PRM_PATH):
            return JSONResponse(status_code=404, content={"error": "not_found"})

        local = self._local_of(request)
        if local is None:
            logger.error("local mode is selected but no standalone identity was assembled")
            return JSONResponse(
                status_code=503,
                content={
                    "error": "service_unavailable",
                    "message": "identity verification is not configured",
                },
            )
        return await self._dispatch_local(request, call_next, local)

    def _local_of(self, request: Request) -> Any | None:
        """The standalone identity, preferring the process's live one.

        Same reasoning as :meth:`_verifier_of`: ``serve all`` builds the
        container once and hands it to both listeners, while a container built
        inside a lifespan publishes its identity later.
        """
        container = getattr(request.app.state, "container", None)
        live = getattr(container, "local_identity", None)
        return live if live is not None else self._local

    # -- agentplane: the console JWT -------------------------------------------

    async def _dispatch_console(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        """Accept the console JWT, then check the scope of the matched route."""
        if request.method == "GET" and request.url.path.startswith(PRM_PATH):
            # Discovery is the one document a client needs *before* it can
            # authenticate, so publishing it here makes the 401 challenge
            # actionable on this listener itself.
            return self._document(request)

        verifier = self._verifier_of(request)
        if verifier is None:
            logger.error("agentplane mode is selected but no token verifier was assembled")
            return JSONResponse(
                status_code=503,
                content={
                    "error": "service_unavailable",
                    "message": "identity verification is not configured",
                },
            )

        token = self._bearer_of(request)
        if token is None:
            return self._unauthorized(
                "Missing or invalid Authorization header", self._bare_challenge()
            )

        try:
            principal = await verifier.verify(token)
        except Unauthenticated as exc:
            # The cause belongs in the service's log: the caller proved nothing,
            # so naming which check failed only helps an attacker.
            logger.info("console token refused: %s", exc)
            principal = None
        if principal is None:
            return self._unauthorized(
                "Invalid access token",
                resource_metadata_challenge(self._config, error="invalid_token"),
            )

        route_scope = RESTScopes.required(request.method, request.url.path)
        if route_scope is None:
            # Not a route this listener serves: the router answers 404 (or 405),
            # which is the honest reply to a request for something that does not
            # exist. Every route that *is* served has a scope (asserted when the
            # app is assembled).
            request.state.principal = principal
            return await call_next(request)
        if not principal.has_scope(route_scope):
            return self._forbidden(
                f"missing scope: {route_scope}",
                scope_challenge(self._config, route_scope),
            )

        request.state.principal = principal
        return await call_next(request)

    def _verifier_of(self, request: Request) -> Any | None:
        """The verifier to verify with, preferring the process's own.

        A container handed to the app at assembly carries the shared verifier;
        one built inside the lifespan (``serve rest``) publishes it later, and
        this looks it up per request so the REST and MCP listeners of one process
        really do use one object.
        """
        container = getattr(request.app.state, "container", None)
        live = getattr(container, "identity_verifier", None)
        return live if live is not None else self._verifier

    def _document(self, request: Request) -> Response:
        """The RFC 9728 document, or the honest 404 when there is none."""
        from rhosocial.agentplane.shell.mcp.metadata import CACHE_CONTROL

        document = protected_resource_metadata(self._config, self._verifier_of(request))
        if document is None:
            return JSONResponse(status_code=404, content={"error": "not_found"})
        return JSONResponse(content=document, headers={"Cache-Control": CACHE_CONTROL})

    def _bare_challenge(self) -> str:
        """The challenge for a request that presented no credential.

        RFC 6750 §3.1 says such a challenge carries no error code: there is no
        failed attempt to name, only a resource that requires one.
        """
        return f'Bearer resource_metadata="{protected_resource_metadata_url(self._config)}"'

    # -- local: the standalone identity ----------------------------------------

    async def _dispatch_local(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
        local: Any,
    ) -> Response:
        """Accept a local token, then check the scope of the matched route.

        The token is a row read -- ``local_tokens`` plus the account row --
        resolved by the one shared ``AsyncLocalTokenVerifier``, so revocation
        and account state are one fact for REST and MCP. An *absent* credential
        takes no connection; a presented one costs one short borrow, which is
        the price of a revocable credential.
        """
        token = self._bearer_of(request)
        if token is None:
            return self._unauthorized("Missing or invalid Authorization header", "Bearer")

        principal = await local.verify(token)
        if principal is None:
            return self._unauthorized("Invalid access token", 'Bearer error="invalid_token"')

        route_scope = RESTScopes.required(request.method, request.url.path)
        if route_scope is not None and not principal.has_scope(route_scope):
            return self._forbidden(
                f"missing scope: {route_scope}",
                f'Bearer error="insufficient_scope", scope="{route_scope}"',
            )

        request.state.principal = principal
        return await call_next(request)

    # -- answers ---------------------------------------------------------------

    @staticmethod
    def _bearer_of(request: Request) -> str | None:
        """The bearer token this request presented, or ``None``."""
        header = request.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return None
        return header[len("Bearer ") :].strip() or None

    @staticmethod
    def _unauthorized(message: str, challenge: str | None = None) -> JSONResponse:
        headers = {"WWW-Authenticate": challenge} if challenge else None
        return JSONResponse(
            status_code=401,
            content={"error": "unauthorized", "message": message},
            headers=headers,
        )

    @staticmethod
    def _forbidden(message: str, challenge: str | None = None) -> JSONResponse:
        headers = {"WWW-Authenticate": challenge} if challenge else None
        return JSONResponse(
            status_code=403,
            content={"error": "forbidden", "message": message},
            headers=headers,
        )
