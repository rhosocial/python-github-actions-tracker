# src/rhosocial/github_actions_tracker/adapters/rest/middleware/auth.py
"""API Key authentication middleware for REST API.

The check itself lives in :mod:`rhosocial.github_actions_tracker.authorization`:
one comparison, in one place, for REST and MCP alike, done on bytes so a
non-ASCII token is refused instead of raising. What this middleware adds is only
the routing of the question -- which paths need a key, and which are exempt.

The credential depends on the deployment's identity system
(``GHAT_IDENTITY_MODE``), selected once and never per request:

* ``static`` / ``agentplane`` -- the operator key (``GHAT_API_KEY``), exactly as
  before. An empty key disables REST authentication entirely: the
  local-development mode the CLI warns about at startup.
* ``local`` -- the bundled rhosocial-user application's credentials: an opaque
  access token as ``Authorization: Bearer``, or the ``RHOSOCIAL_SESSION``
  browser cookie. The static key is **ignored** in this mode, never consulted as
  a fallback; the local identity check opens the identity pool (and only that
  pool) before any tracker connection exists.

Webhook endpoints (under /webhooks/) bypass API key validation
and use GitHub signature verification instead.
Health/readiness endpoints are exempt.

Note: the middleware returns ``JSONResponse`` instead of raising
``HTTPException``. Under ``BaseHTTPMiddleware`` a raised exception escapes
the exception-handler chain and surfaces as a 500, so the status code is
produced directly.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, Response

logger = logging.getLogger(__name__)

__all__ = ["ApiKeyMiddleware"]


class ApiKeyMiddleware(BaseHTTPMiddleware):
    """API Key authentication middleware.

    Validates the Bearer token in the Authorization header against the static
    operator key the process was configured with -- or, in ``local`` identity
    mode, against the identity application's session / access-token tables.

    The key comes from the application's authorization service when the app
    published one, so the REST listener and the MCP listener compare against
    the same value; the environment variable is the fallback for an app that
    never wired a container (a unit test driving the middleware directly).
    """

    #: Probes, unauthenticated by necessity: an orchestrator holds no API key,
    #: and a 401 on a probe path reads as "the service is down".
    HEALTH_PATHS = frozenset({"/health", "/healthz", "/livez", "/readyz"})

    def __init__(self, app: object, api_key: str | None = None) -> None:
        super().__init__(app)  # type: ignore[arg-type]
        self.api_key = api_key or os.getenv("GHAT_API_KEY", "")

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        """Process the request through the middleware."""
        # Webhook endpoints use signature verification, skip API key check
        if request.url.path.startswith("/webhooks/"):
            return await call_next(request)

        # Health check endpoints require no authentication
        if request.url.path in self.HEALTH_PATHS:
            return await call_next(request)

        identity = self._identity_settings(request)
        if identity is not None and identity.is_local:
            # The selected identity system is authoritative: the static key is
            # not consulted, even when it is configured.
            return await self._dispatch_local(request, call_next, identity)

        # Empty authorization is a supported local-development mode. The
        # protocol endpoint is then open, and the CLI logs a warning at start.
        # Comparing against an empty key would instead accept "Bearer " and
        # reject an absent header, which is neither authenticated nor open.
        if not self._configured(request):
            return await call_next(request)

        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            return self._unauthorized("Missing or invalid Authorization header")

        token = auth_header[len("Bearer ") :]
        if not self._verify(request, token):
            return self._forbidden("Invalid API key")

        return await call_next(request)

    async def _dispatch_local(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
        identity: Any,
    ) -> Response:
        """Authenticate through the local identity application, then continue.

        The check runs before the tracker's connection scope, and the adapter
        opens the identity pool for the duration of the lookup only -- a request
        that cannot be authenticated never touches the tracker's pool.
        """
        local_identity = self._local_identity(request)
        if local_identity is None:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "identity_unavailable",
                    "message": "local identity mode is selected but no identity adapter exists",
                },
            )
        credential = self._local_credential(request, identity)
        if credential is None:
            return self._unauthorized("Missing local identity credential")
        kind, raw = credential
        if kind == "bearer":
            principal = await local_identity.access_token_principal(raw)
        else:
            principal = await local_identity.session_principal(raw)
        if principal is None:
            return self._forbidden("Invalid identity credential")
        # The routes may read who the caller is; nothing here decides scopes for
        # the legacy REST surface, which is the operator's all-or-nothing one.
        request.state.principal = principal
        return await call_next(request)

    @staticmethod
    def _container_of(request: Request) -> Any:
        app = getattr(request, "app", None)
        state = getattr(app, "state", None)
        return getattr(state, "container", None)

    def _identity_settings(self, request: Request) -> Any:
        """The deployment's identity settings, from its container when wired."""
        container = self._container_of(request)
        settings = getattr(container, "settings", None)
        if settings is None:
            from ....config import get_settings

            settings = get_settings()
        return getattr(settings, "identity", None)

    def _local_identity(self, request: Request) -> Any:
        """The container's local identity adapter, if this process has one."""
        return getattr(self._container_of(request), "local_identity", None)

    @staticmethod
    def _local_credential(request: Request, identity: Any) -> tuple[str, str] | None:
        """The local credential a request carries: bearer first, then cookie."""
        header = request.headers.get("Authorization", "")
        if header.startswith("Bearer "):
            token = header[len("Bearer ") :].strip()
            if token:
                return "bearer", token
        cookie_name = getattr(identity, "session_cookie", "RHOSOCIAL_SESSION")
        cookie = request.cookies.get(cookie_name)
        if cookie:
            return "session", cookie
        return None

    def _configured(self, request: Request) -> bool:
        """Whether this deployment answers with a key at all."""
        authorization = _authorization_of(request)
        if authorization is not None:
            return bool(authorization.api_key_configured)
        return bool(self.api_key)

    def _verify(self, request: Request, token: str) -> bool:
        """Compare a presented bearer token against the configured key.

        Delegated to the authorization service when the application published
        one, so there is exactly one implementation of the question -- and it is
        a constant-time comparison on bytes, which the ``!=`` this replaces was
        not. The fallback keeps this middleware testable on its own, with no
        application wired.
        """
        authorization = _authorization_of(request)
        if authorization is not None:
            return bool(authorization.verify_bearer(token))
        from ....authorization import AuthorizationService

        return AuthorizationService(api_key=self.api_key).verify_bearer(token)

    @staticmethod
    def _unauthorized(message: str) -> JSONResponse:
        return JSONResponse(status_code=401, content={"error": "unauthorized", "message": message})

    @staticmethod
    def _forbidden(message: str) -> JSONResponse:
        return JSONResponse(status_code=403, content={"error": "forbidden", "message": message})


def _authorization_of(request: Request) -> Any:
    """The application's authorization service, or ``None`` before one exists."""
    app = getattr(request, "app", None)
    state = getattr(app, "state", None)
    container = getattr(state, "container", None)
    return getattr(container, "authorization", None)
