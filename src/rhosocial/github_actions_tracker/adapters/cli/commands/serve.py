# src/rhosocial/github_actions_tracker/adapters/cli/commands/serve.py
"""rhosocial-github-actions-tracker serve command."""

from __future__ import annotations

import argparse
import asyncio
import logging
import socket
from typing import TYPE_CHECKING, Any

from rhosocial.activerecord.backend.impl.postgres.async_support import run_coroutine

if TYPE_CHECKING:
    from ....config import StepUpSettings

log = logging.getLogger(__name__)


def _dual_stack_socket(host: str, port: int) -> socket.socket:
    """Bind the wildcard IPv6 address so it also accepts IPv4.

    ``host="::"`` reads as "every address" to anyone configuring a listener, and
    on Linux a socket bound there is normally dual-stack. It is not on every
    kernel: ``IPV6_V6ONLY`` defaults to 1 in some container namespaces, and
    uvicorn does not touch the flag, so the server ends up reachable on IPv6 only
    and an IPv4 client is refused with "connection refused" -- which looks like
    the service is down rather than bound to the wrong family.

    Clearing the flag before the bind is the difference between "IPv6" and
    "both". A kernel that refuses the option (it is not settable everywhere) is
    left alone: making the listen fail for a nicety would be worse than the
    narrow binding.
    """
    sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
    except OSError:
        log.debug("this kernel refuses to clear IPV6_V6ONLY; binding IPv6 only")
    sock.bind((host, port))
    return sock


#: The listeners this service can run, in the order a mixed start lists them.
#: They are separate *applications* -- REST is bearer JSON, Web is session
#: HTML, MCP is the agent channel, webhook is GitHub's callback -- and a
#: process may host any subset of them.
SERVICES: tuple[str, ...] = ("rest", "web", "mcp", "webhook")


def _selected(services: list[str]) -> tuple[str, ...]:
    """Expand ``all`` and keep the declaration order, once each."""
    if "all" in services:
        return SERVICES
    chosen = set(services)
    return tuple(name for name in SERVICES if name in chosen)


def run(args: argparse.Namespace) -> None:
    """Execute the serve command.

    Args:
        args: Parsed command-line arguments
    """
    from ....config import get_settings
    from ....observability.bootstrap import apply_logging_policy

    resolved = get_settings()
    # The level is a service-process setting, and until now it was read into
    # settings and applied nowhere -- the library's quiet default held, so an
    # operator who set INFO to see queries got the same silence as WARNING.
    apply_logging_policy(resolved.service.log_level)
    settings = resolved.service
    services = _selected(args.service)
    if len(services) == 1:
        _resolve_bind_defaults(services[0], args, settings)
    else:
        # --host/--port name one listener; several listeners each have their
        # configured address, so the flags would be ambiguous.
        args.host, args.port = None, None

    # A listener cannot start without its database. Prove the connection before
    # uvicorn owns startup: a failure in a lifespan is printed by uvicorn as a
    # stack trace, while here it becomes one actionable line and a clean exit.
    _preflight_identity(resolved, services)
    _preflight_database(resolved)

    if len(services) > 1:
        _serve_many(services, settings, step_up=resolved.step_up)
    elif services[0] == "rest":
        _serve_rest(args, settings)
    elif services[0] == "web":
        _serve_many(services, settings, step_up=resolved.step_up, override=(args.host, args.port))
    elif services[0] == "mcp":
        _serve_mcp(args, settings)
    elif services[0] == "webhook":
        _serve_webhook(args, settings)


def _preflight_identity(settings: Any, services: tuple[str, ...]) -> None:
    """Refuse a ``local`` deployment that could not authenticate anyone.

    ``local`` mode has exactly one credential: the standalone identity. A
    deployment that named no session secret, or that installed no
    ``rhosocial-user``, cannot sign a browser in or verify a token, so it is
    told here rather than at the first request. The webhook listener is the one
    surface that needs neither -- it authenticates GitHub by signature -- so a
    webhook-only process is not held to that requirement.
    """
    from ....config import LocalIdentitySettings
    from ....schema.identity import IdentityTables

    identity = settings.identity
    if identity.uses_oauth or services == ("webhook",):
        return
    problems: list[str] = []
    if not settings.local_identity.configured:
        problems.append(
            f"set {LocalIdentitySettings.SESSION_SECRET_ENV}: local mode signs "
            "browser sessions with it"
        )
    if not IdentityTables.available():
        problems.append("install the optional rhosocial-user library")
    if not problems:
        return

    import sys

    print(
        f"{identity.SYSTEM_ENV}={identity.system.value} cannot serve requests: "
        + "; ".join(problems)
        + ".",
        file=sys.stderr,
    )
    raise SystemExit(1)


def _preflight_database(settings: Any) -> None:
    """Fail fast, and clearly, when the database is not reachable at startup.

    Every listener needs the database before it can serve: the controllers read
    the PAT and the webhook secrets from it while the app is starting. Trying
    that connection here -- before uvicorn installs its lifespan handlers --
    keeps an unreachable database from becoming a wall of psycopg traceback with
    a generic "Application startup failed" at the end. The operator gets the
    coordinates that failed and the usual causes instead.
    """
    from rhosocial.activerecord.backend.errors import ConnectionError as BackendConnectionError

    from ....database import connection_failure_message

    async def probe() -> None:
        from rhosocial.activerecord.backend.impl.postgres.backend import AsyncPostgresBackend

        from ....database import Database

        # One direct connection, not a pool: the pool warms min_size backends
        # eagerly with the driver's own long timeout, which would hang the
        # preflight for minutes before reporting an unreachable database.
        config = Database.connection_config(settings)
        config.connect_timeout = 5
        backend = AsyncPostgresBackend(connection_config=config)
        try:
            await backend.connect()
        finally:
            await backend.disconnect()

    try:
        run_coroutine(probe())
    except BackendConnectionError as exc:
        # One message, on stderr, no traceback: the failure is external to the
        # process, so a stack trace adds nothing the operator can act on.
        import sys

        print(connection_failure_message(settings, exc), file=sys.stderr)
        raise SystemExit(1) from None


def _resolve_bind_defaults(service: str, args: argparse.Namespace, settings: Any) -> None:
    """Fill unspecified --host/--port from the configured values."""
    defaults = {
        "rest": (settings.rest_host, settings.rest_port),
        "web": (settings.web_host, settings.web_port),
        "mcp": (settings.mcp_host, settings.mcp_port),
        "webhook": (settings.webhook_host, settings.webhook_port),
    }
    host, port = defaults.get(service, (settings.rest_host, settings.rest_port))
    if args.host is None:
        args.host = host
    if args.port is None:
        args.port = port


def _serve(
    coro_factory,
    host: str,
    port: int,
    *,
    ssl_certfile: str = "",
    ssl_keyfile: str = "",
) -> None:
    """Run a uvicorn server on a loop psycopg accepts on Windows.

    psycopg cannot drive sockets on the ProactorEventLoop, so the server runs on
    a SelectorEventLoop. Which loop that is, and how it is installed and closed,
    belongs to the backend's ``async_support`` module -- it is the same question
    the backend's own CLIs answer, and one answer here would drift from theirs.
    Uvicorn is driven with its ``Server.serve()`` API instead of the blocking
    ``uvicorn.run()`` (which installs its own loop and would undo the choice).

    ``ssl_certfile`` / ``ssl_keyfile`` are a full-chain PEM and its key; both
    empty (the default) serves plain HTTP, which is what the local-only REST
    and MCP listeners use. The webhook listener needs them because GitHub
    refuses an http callback URL.
    """
    import uvicorn

    config = uvicorn.Config(
        app=coro_factory(),
        host=host,
        port=port,
        log_level="info",
        ssl_certfile=ssl_certfile or None,
        ssl_keyfile=ssl_keyfile or None,
    )
    server = uvicorn.Server(config)

    # ``::`` means both families; see :func:`_dual_stack_socket`. Every other
    # host (including 0.0.0.0) keeps uvicorn's own binding.
    sockets = [_dual_stack_socket(host, port)] if ":" in host else None
    run_coroutine(server.serve(sockets=sockets))


def _serve_rest(args: argparse.Namespace, settings: Any) -> None:
    """Start REST API server."""
    from ...rest.app import create_app

    _serve(
        create_app,
        args.host,
        args.port,
        ssl_certfile=settings.rest_ssl_certfile,
        ssl_keyfile=settings.rest_ssl_keyfile,
    )


def _serve_mcp(args: argparse.Namespace, settings: Any) -> None:
    """Start MCP server.

    The MCP listener can terminate TLS as well: a deployment that gives it its
    own name and certificate wants the agents' traffic encrypted too, and the
    alternative -- publishing a plain-HTTP admin surface to the internet --
    is worse than one more certificate path in the environment.

    The delegated tools are offered only when ``GHAT_DELEGATED_WEB_URL`` names
    a browser endpoint: a link nobody can open is worse than no link. Their
    store binds to the process pool inside the SDK's lifespan, so this listener
    never opens a second pool.
    """
    from ....agentplane_app import DELEGATED_PURPOSES
    from ....controllers.delegated import LateBoundDelegatedLinkStore
    from ...mcp.server import create_mcp_app

    store = None
    if settings.delegated_web_url:
        store = LateBoundDelegatedLinkStore(
            base_url=settings.delegated_web_url,
            usages=DELEGATED_PURPOSES.values(),
        )
    task_store = _task_store(settings, database=None)
    _serve(
        lambda: create_mcp_app(
            delegated_store=store,
            task_store=task_store,
            backchannel=settings.mcp_backchannel,
            session_idle_timeout=settings.mcp_session_idle_timeout,
        ),
        args.host,
        args.port,
        ssl_certfile=settings.mcp_ssl_certfile,
        ssl_keyfile=settings.mcp_ssl_keyfile,
    )


def _serve_webhook(args: argparse.Namespace, settings: Any) -> None:
    """Start webhook receiver server (same app factory as REST, different routes).

    The receiver terminates TLS itself: GitHub delivers only to an https URL
    with a publicly trusted certificate, so the configured full-chain PEM and
    its key are handed to uvicorn here. Without them the listener serves plain
    HTTP and GitHub refuses to register the callback.

    It is the same ``create_app`` shell as REST, with two differences:
    ``surface`` and the route set. This listener registers only the delivery
    route (plus the shared probes and metrics); it does not answer ``/api/v1``.
    Its every request is a delivery verified from the in-memory secret
    snapshot, so "the snapshot never loaded" makes *this* listener unable to
    answer -- which is what its readiness probe says, while the REST listener
    on the same container stays ready and reports the same fact.
    """
    from ...rest.app import create_app

    _serve(
        lambda: create_app(surface="webhook"),
        args.host,
        args.port,
        ssl_certfile=settings.webhook_ssl_certfile,
        ssl_keyfile=settings.webhook_ssl_keyfile,
    )


def _serve_many(
    services: tuple[str, ...],
    settings: Any,
    *,
    step_up: StepUpSettings,
    override: tuple[str | None, int | None] | None = None,
) -> None:
    """Run several listeners in one process over one pool and one container.

    The listeners are separate applications -- REST is bearer JSON, Web is
    session HTML, MCP is the agent channel, webhook is GitHub's callback -- but
    they share the process's database and controllers. uvicorn runs the lifespan
    once per server, so handing every server the same container is what keeps
    one pool and one set of controllers; a second startup would otherwise build
    its own while the first server is serving.

    ``override`` is the single-listener case's ``--host/--port``: it names the
    one server being started, and is ignored when several run together (their
    addresses come from the configuration).
    """
    import uvicorn

    from ...mcp.server import create_mcp_app
    from ...rest.app import create_app

    def _address(name: str, host: str, port: int) -> tuple[str, int]:
        if override is not None and len(services) == 1:
            return override[0] or host, override[1] or port
        return host, port

    async def serve_all() -> None:
        from ....agentplane_app import build_delegated_store, require_step_up
        from ....container import Container
        from ....database import Database
        from ...web.app import create_web_app

        database = await Database.create()
        try:
            # A cold start cannot serve without its database; report an
            # unreachable one as one actionable line, not a backend traceback.
            async with database.startup_connection():
                container = await Container.start(database)
            listeners: list[tuple[uvicorn.Config, list[socket.socket] | None]] = []
            for name in services:
                if name == "rest":
                    host, port = _address(name, settings.rest_host, settings.rest_port)
                    listeners.append(
                        (
                            uvicorn.Config(
                                create_app(container), host=host, port=port, log_level="info"
                            ),
                            _listen_sockets(host, port),
                        )
                    )
                elif name == "webhook":
                    host, port = _address(name, settings.webhook_host, settings.webhook_port)
                    listeners.append(
                        (
                            uvicorn.Config(
                                create_app(container, surface="webhook"),
                                host=host,
                                port=port,
                                log_level="info",
                                ssl_certfile=settings.webhook_ssl_certfile or None,
                                ssl_keyfile=settings.webhook_ssl_keyfile or None,
                            ),
                            _listen_sockets(host, port),
                        )
                    )
                elif name == "web":
                    host, port = _address(name, settings.web_host, settings.web_port)
                    # The standalone sign-in, when this deployment serves one.
                    # ``None`` leaves the Keycloak cookie resolver (or nobody)
                    # in place, so the console deployment is unchanged.
                    from ...web.local_login import LocalWebLogin

                    login = LocalWebLogin.from_container(container)
                    from ....controllers.user_task import AsyncUserTaskStore

                    listeners.append(
                        (
                            uvicorn.Config(
                                create_web_app(
                                    container,
                                    store=build_delegated_store(
                                        database=database,
                                        base_url=_delegated_base(settings, port),
                                    ),
                                    task_store=AsyncUserTaskStore(
                                        database=database,
                                        base_url=(
                                            settings.task_web_url
                                            or f"http://127.0.0.1:{port}"
                                        ),
                                        ttl_seconds=settings.task_ttl_seconds,
                                    ),
                                    identity_resolver=(
                                        login.resolve if login is not None else _web_identity()
                                    ),
                                    authorize=_web_admin_check(),
                                    login_url=(
                                        settings.login_url
                                        or (login.login_path if login is not None else "")
                                    ),
                                    login_surface=(login if login is not None else None),
                                    directory_sync_token=settings.directory_sync_token,
                                    asset_base_url=settings.web_asset_base_url,
                                    step_up=require_step_up(
                                        step_up=step_up,
                                        login_url=(
                                            settings.login_url
                                            or (login.login_path if login is not None else "")
                                        ),
                                    ),
                                ),
                                host=host,
                                port=port,
                                log_level="info",
                                ssl_certfile=settings.web_ssl_certfile or None,
                                ssl_keyfile=settings.web_ssl_keyfile or None,
                            ),
                            _listen_sockets(host, port),
                        )
                    )
                elif name == "mcp":
                    host, port = _address(name, settings.mcp_host, settings.mcp_port)
                    mcp_store = None
                    if settings.delegated_web_url:
                        mcp_store = build_delegated_store(
                            database=database,
                            base_url=settings.delegated_web_url,
                        )
                    task_store = _task_store(settings, database=database)
                    listeners.append(
                        (
                            uvicorn.Config(
                                create_mcp_app(
                                    container=container,
                                    delegated_store=mcp_store,
                                    task_store=task_store,
                                    backchannel=settings.mcp_backchannel,
                                    session_idle_timeout=settings.mcp_session_idle_timeout,
                                ),
                                host=host,
                                port=port,
                                log_level="info",
                                ssl_certfile=settings.mcp_ssl_certfile or None,
                                ssl_keyfile=settings.mcp_ssl_keyfile or None,
                            ),
                            _listen_sockets(host, port),
                        )
                    )
            await asyncio.gather(
                *(uvicorn.Server(config).serve(sockets=sockets) for config, sockets in listeners)
            )
        finally:
            await database.close()

    run_coroutine(serve_all())


def _listen_sockets(host: str, port: int) -> list[socket.socket] | None:
    """The dual-stack socket for ``::``, or ``None`` to let uvicorn bind."""
    return [_dual_stack_socket(host, port)] if ":" in host else None


def _task_store(settings: Any, *, database: Any) -> Any:
    """The task store this deployment runs, or ``None`` when no URL is published."""
    if not settings.task_web_url:
        return None
    from ....controllers.user_task import AsyncUserTaskStore

    return AsyncUserTaskStore(
        database=database,
        base_url=settings.task_web_url,
        ttl_seconds=settings.task_ttl_seconds,
    )


def _delegated_base(settings: Any, web_port: int) -> str:
    """The address links point at: the configured one, or this host's web port."""
    if settings.delegated_web_url:
        return settings.delegated_web_url
    return f"http://127.0.0.1:{web_port}"


def _web_identity() -> Any:
    """The browser session resolver, when the identity block selects Keycloak.

    The login itself happens in the user-facing app: this service only reads the
    session cookie (``GHAT_ACCESS_COOKIE``, default ``RHOSOCIAL_ACCESS``) and
    verifies the JWT locally (cached JWKS, no call to the issuer on the request
    path). The issuer, the audience and the key publication URL come from the
    canonical identity block, so this surface verifies against the same values
    as the MCP listener -- the framework's ``AsyncKeycloakResolver`` (backed by
    ``AsyncJwksCache``) is the verifier, not a second implementation. Outside
    ``agentplane`` mode there is no session to read, and the pages treat every
    visitor as anonymous.
    """
    from ....config import IdentitySettings

    identity = IdentitySettings.from_env()
    if not identity.uses_oauth:
        return None
    from rhosocial.agentplane.security.keycloak import AsyncKeycloakResolver, KeycloakConfig

    from ...web.session import WebSessionIdentity

    return WebSessionIdentity(
        AsyncKeycloakResolver(
            KeycloakConfig(
                issuer=identity.issuer,
                audience=identity.audience,
                jwks_uri=identity.jwks_uri,
            )
        ),
        cookie_name=identity.access_cookie,
    )


def _web_admin_check() -> Any:
    """Who may open the capture console: a principal with the admin scope.

    The web middleware resolves the session once and leaves it on
    ``request.state.principal``; this check is synchronous, so it only reads
    that value. With no session or no scope the console stays refused, exactly
    as the adapter's default does.
    """
    from ...mcp.scopes import ADMIN_SCOPE

    def authorize(request: Any) -> bool:
        principal = getattr(request.state, "principal", None)
        if principal is None:
            return False
        if principal.has_scope(ADMIN_SCOPE):
            return True
        # Keycloak realm roles are the browser's admin vocabulary. The user
        # app cannot request tracker scopes for a user, while the realm role
        # is already part of the standard ``roles`` client scope.
        realm_access = (getattr(principal, "claims", {}) or {}).get("realm_access", {})
        roles = realm_access.get("roles", []) if isinstance(realm_access, dict) else []
        return "service-admin" in roles

    return authorize
