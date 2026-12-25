# src/rhosocial/github_actions_tracker/adapters/rest/app.py
"""FastAPI application factory for GitHub Actions Tracker REST API."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ... import __version__
from ...build import build_info
from ...config import IdentitySettings, get_settings
from ...container import Container
from ...core.exceptions import GhatError as CoreGhatError
from ...database import Database
from ...observability.exposition import MetricsMiddleware
from ..common.errors import GhatError, from_core_exception
from .middleware.auth import RestAuthMiddleware
from .routes import capture, jobs, repositories, runs, tokens, workflows
from .scopes import RESTScopes

#: The path prefix the webhook receiver owns. Kept here so the middleware and
#: the route module cannot spell it differently.
WEBHOOK_PREFIX = "/webhooks/"

#: Where the REST API lives, and the routers it is made of. One tuple so the
#: registration and the scope check at assembly cannot disagree about the set.
API_PREFIX = "/api/v1"
API_ROUTERS: tuple = (
    workflows.router,
    runs.router,
    jobs.router,
    repositories.router,
    tokens.router,
    capture.router,
)


def _error_response(exc: GhatError) -> JSONResponse:
    """Render one adapter error in the wire envelope shared by both handlers."""
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": exc.code.value,
            "message": exc.message,
            "details": exc.details,
        },
    )


def _mount_webhook_shell(app: FastAPI, container: Container) -> None:
    """Register the agentplane webhook receiver (replaces the legacy router).

    Mounted from the lifespan because the container may be built there, and
    only by the webhook listener: a REST process must not answer deliveries it
    was never exposed for. The shell owns ``/webhooks/github``; the tracker's
    own probes and middleware stay where they are (``probes=False``). A
    container with no webhook controller (a bare test double) gets no receiver.
    """
    if getattr(app.state, "agentplane_webhook_mounted", False):
        return
    webhook = getattr(container, "webhook", None)
    if webhook is None:
        return
    from ...agentplane_app import build_webhook_application

    application = build_webhook_application(
        container,
        authorization=getattr(container, "authorization", None),
        webhook=webhook,
        database=getattr(container, "database", None),
    )
    application.mount_rest(app, probes=False)
    app.state.agentplane_webhook_mounted = True


def create_app(
    container: Container | None = None,
    *,
    database: Database | None = None,
    surface: str = "rest",
) -> FastAPI:
    """Create and configure the FastAPI application.

    Args:
        container: The controllers this application serves from. ``serve all``
            runs two uvicorn servers -- REST and the webhook receiver -- and
            uvicorn runs the lifespan once per server; handing both the same
            container keeps one pool and one set of controllers, and keeps a
            second startup from replacing what the first server is serving.
        database: The process's database seam, when the caller owns it but has
            not built a container yet (``serve all`` does exactly that). Ignored
            when ``container`` is given.
        surface: Which listener this instance is: ``"rest"`` or ``"webhook"``.
            The two share one shell (middleware, probes, metrics) but not their
            routes: a REST listener never registers the webhook receiver, and a
            webhook listener never registers ``/api/v1``. The difference in
            readiness remains: the webhook receiver verifies every delivery from
            the in-memory snapshot, so "the snapshot never loaded" makes *that*
            listener unable to answer, and only that one.

    Returns:
        Configured FastAPI application instance.
    """
    if surface not in ("rest", "webhook"):
        raise ValueError(f"unknown surface: {surface!r}")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        """Open the database scope this application serves from.

        A container handed in is already wired to its database and is used as
        is; otherwise the pool is created here and closed at shutdown. Every
        request coroutine acquires its own connection, so concurrent requests
        never share one. The scope is opened per request by the middleware
        below, not here.
        """
        ready = container
        owned: Database | None = None
        if ready is None:
            owned = database if database is not None else await Database.create(get_settings())
            # The controllers are built once, inside a bound connection:
            # resolving the ambient PAT is a query like any other. A database
            # that is not reachable yet is reported as one actionable line
            # rather than a backend traceback.
            startup = getattr(owned, "startup_connection", None) or owned.connection
            async with startup():
                ready = await Container.start(owned)
        app.state.container = ready

        # The webhook receiver belongs to the webhook listener only: mounting it
        # here for every surface is what let a REST process accept deliveries.
        # `serve webhook` builds it inside this lifespan, so assembly-time
        # wiring would capture None; it is registered before any request is
        # served.
        if surface == "webhook":
            _mount_webhook_shell(app, ready)
        # The capture queue's consumer, when this deployment runs one. The
        # webhook only enqueues; this is the other half, and it is idempotent
        # because `serve all` runs two lifespans over one container.
        worker = getattr(ready, "capture_worker", None)
        if worker is not None:
            await worker.start()
        try:
            yield
        finally:
            if worker is not None:
                await worker.stop()
            if owned is not None:
                await owned.close()

    app = FastAPI(
        title="GitHub Actions Tracker API",
        description="GitHub Actions status tracking and automation service",
        version=__version__,
        lifespan=lifespan,
    )
    #: Which listener this app is; tests and probes read it instead of guessing
    #: from the route table.
    app.state.surface = surface
    # The settings this listener was assembled with: the identity block that
    # decides which credential opens it, and the build stamp its probes report,
    # both come from here, so an adapter never reads the environment itself. A
    # container handed in already carries them; without one the process settings
    # stand at their place.
    settings = getattr(container, "settings", None) or get_settings()

    # A container handed in is available from the moment the app exists, so a
    # caller that swaps the lifespan (a test driving an in-memory database) does
    # not have to publish it a second time.
    if container is not None:
        app.state.container = container

    # Middleware, registered in reverse execution order.
    #
    # ``add_middleware`` inserts at the head of the list and the stack is built
    # by wrapping that list backwards, so the *last* registration ends up
    # outermost. Registering the connection scope first therefore makes it the
    # innermost layer -- it runs after authentication, which is the whole point:
    # a request that fails its bearer check, or a delivery that cannot be
    # verified, must not have taken a connection out of the pool to find that
    # out.
    #
    # Previous order (auth inside the scope) meant an unauthenticated caller
    # could hold a pooled connection for as long as they cared to send a body.

    # Per-request database scope: one pooled connection for the duration of the
    # request, so a request and a tool call resolve the models identically.
    @app.middleware("http")
    async def scope_database(request: Request, call_next):
        """Give this request its own connection.

        Probes are exempt: ``/livez`` must do no I/O at all (a liveness probe
        that acquires a connection turns a saturated pool into a restart loop),
        and ``/readyz`` asks the database itself, with its own timeout, so
        acquiring a connection here would only widen what it is measuring.

        So is the webhook receiver: a delivery is verified from the in-memory
        snapshot before the signature is known to be real, and holding a
        connection while an unverified client streams a body is what let ten
        slow deliveries saturate the pool. The route opens its own scope once
        the delivery is accepted.
        """
        if request.url.path in RestAuthMiddleware.HEALTH_PATHS:
            return await call_next(request)
        if request.url.path.startswith(WEBHOOK_PREFIX):
            return await call_next(request)
        current = getattr(app.state, "container", None)
        if current is None or current.database is None:
            return await call_next(request)
        # No request-level connection: the controllers borrow one per database
        # operation, so a GitHub call, a log download or a retry sleep inside
        # this request holds no connection.
        return await call_next(request)

    # Authentication: the credential check is memory -- a constant-time key
    # comparison, or a cached-key-set JWT verification -- so it runs before the
    # connection scope and answers 401 without one. Which credential counts is
    # the deployment's identity block: the static key in ``local`` mode, the
    # console JWT (verified by the container's shared verifier) in
    # ``agentplane`` mode. Nothing here reads ``GHAT_API_KEY`` directly; in
    # ``agentplane`` mode the block resolves it to the empty string.
    identity = getattr(settings, "identity", None) or IdentitySettings.from_env()
    app.add_middleware(
        RestAuthMiddleware,
        identity=identity,
        verifier=getattr(container, "identity_verifier", None),
    )

    # Metrics: counted per request, served from /metrics. Wrapped around the
    # application rather than registered as a Starlette middleware so the two
    # listeners -- this one and the MCP SDK's own ASGI app -- carry the same
    # implementation of the same question. Being outermost also means a scrape
    # is answered here and never reaches the connection scope.
    app.add_middleware(MetricsMiddleware, protocol="rest")

    # Register routes. Each listener owns its own set: the REST routers are for
    # the REST listener alone, and the webhook shell is mounted by the webhook
    # listener's lifespan (see `_mount_webhook_shell`).
    if surface == "rest":
        # Every API route must declare the scope it needs *before* it can be
        # reached, so a route added without an entry fails here at assembly
        # rather than answering to a token that was never checked.
        RESTScopes.assert_declares(API_PREFIX, API_ROUTERS)
        for router in API_ROUTERS:
            app.include_router(router, prefix=API_PREFIX)

    # Probes. Two questions, deliberately answered by two paths:
    #
    # * ``/livez`` -- is this process alive? No I/O at all. Failing it makes an
    #   orchestrator restart the process, so it must only fail when a restart
    #   can help; a database outage cannot be restarted away, and a liveness
    #   probe that touched the database would turn one outage into a restart
    #   loop that reconnects and amplifies it.
    # * ``/readyz`` -- can this instance serve a request right now? It asks the
    #   database, because every flow reads or writes a row. Failing it removes
    #   the instance from rotation without restarting it.
    #
    # ``/health`` and ``/healthz`` are readiness under the names the compose
    # files and existing monitors already use; their comments promised a
    # database round trip, and this is where that promise is kept.
    #
    # Both probes carry the build stamp (commit, build number, build time). It
    # is the one answer that makes "is the deployment the commit I pushed?"
    # checkable without reading a tool description: ``version`` alone cannot
    # distinguish two images of the same source tree.
    @app.get("/livez")
    async def livez() -> dict:
        """Liveness: the process is running and the event loop answers."""
        return {
            "status": "alive",
            "version": __version__,
            "build": build_info(settings.build).as_dict(),
        }

    @app.get("/readyz")
    @app.get("/health")
    @app.get("/healthz")
    async def readyz() -> JSONResponse:
        """Readiness: this instance can serve -- today, that means the database."""
        current = getattr(app.state, "container", None)
        if current is None:
            return JSONResponse(
                status_code=503,
                content={
                    "status": "not_ready",
                    "build": build_info(settings.build).as_dict(),
                    "checks": {"container": "not built"},
                },
            )
        report = await current.readiness(surface=surface)
        ready = bool(report["ready"])
        return JSONResponse(
            status_code=200 if ready else 503,
            content={
                "status": "ready" if ready else "not_ready",
                "version": __version__,
                "build": build_info(settings.build).as_dict(),
                "checks": report["checks"],
            },
        )

    # Global exception handler for adapter errors raised by the routes.
    @app.exception_handler(GhatError)
    async def tracker_exception_handler(
        request: Request,
        exc: GhatError,
    ) -> JSONResponse:
        """Handle GhatError exceptions."""
        return _error_response(exc)

    # The business core raises its own hierarchy, a different class from the
    # adapter's, so it needs its own translation: without this handler an
    # unsubscribed repository or an unknown workflow id reaches the client as
    # an opaque 500 instead of the 404 it deserves.
    @app.exception_handler(CoreGhatError)
    async def core_exception_handler(
        request: Request,
        exc: CoreGhatError,
    ) -> JSONResponse:
        """Translate a core exception and answer in the same envelope."""
        return _error_response(from_core_exception(exc))

    return app
