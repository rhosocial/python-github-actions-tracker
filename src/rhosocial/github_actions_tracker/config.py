# src/rhosocial/github_actions_tracker/config.py
"""Service configuration.

Settings are read once per process from environment variables; every module
that needs a value goes through :func:`get_settings` instead of reading
``os.environ`` itself, so the vocabulary of variables lives in exactly one
place.

The database defaults match the ``postgres_18`` scenario of
``python-activerecord-postgres/tests/config/postgres_scenarios.yaml``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path


def _load_dotenv() -> None:
    """Load the project ``.env`` into the process environment.

    Existing environment variables are never overwritten, so a value exported
    in the shell still wins over the file. This is what makes ``.env.example``
    operational rather than documentation: copy it to ``.env`` and the service
    picks the values up without any export step.
    """
    root = Path(__file__).resolve().parents[4]
    for candidate in (root / ".env", Path.cwd() / ".env"):
        if not candidate.is_file():
            continue
        for raw in candidate.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


def _int_env(name: str, default: int) -> int:
    """Read an integer environment variable, falling back on a default."""
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _float_env(name: str, default: float) -> float:
    """Read a float environment variable, falling back on a default."""
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _bool_env(name: str, default: bool) -> bool:
    """Read a boolean environment variable, falling back on a default.

    Only the spellings a shell actually sees are accepted: ``1``, ``true``,
    ``yes`` and ``on`` mean true, ``0`` / ``false`` / ``no`` / ``off`` mean
    false, and anything else keeps the default. A variable nobody set and a
    variable set to a typo must not silently become opposite answers, so a
    value that means nothing falls back rather than guessing.
    """
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


#: The identity systems one deployment can select between. Chosen once, at
#: deployment time, and never per request:
#:
#: * ``static`` -- the operator key (``GHAT_API_KEY``) is the only identity;
#: * ``agentplane`` -- Keycloak-issued JWTs, verified locally against the JWKS;
#: * ``local`` -- the bundled rhosocial-user application's opaque session /
#:   access tokens, verified against its own tables.
IDENTITY_MODES: tuple[str, ...] = ("static", "agentplane", "local")

#: What a deployment that selected nothing gets. ``static`` is the historical
#: floor: a single operator with an API key and no identity application.
DEFAULT_IDENTITY_MODE = "static"

#: The cookie the bundled identity application writes its browser session into.
LOCAL_SESSION_COOKIE = "RHOSOCIAL_SESSION"


@dataclass(frozen=True)
class DatabaseSettings:
    """PostgreSQL connection settings."""

    host: str = "localhost"
    port: int = 5432
    username: str = "root"
    password: str = "password"
    database: str = "test_db"
    sslmode: str = "prefer"
    #: The PostgreSQL schema this application owns. Applications are isolated
    #: by schema, not by table-name prefix; ``"public"`` keeps the legacy
    #: layout for a database that has not been migrated yet.
    schema_name: str = "ghat"

    @classmethod
    def from_env(cls) -> DatabaseSettings:
        """Build settings from the ``GHAT_DB_*`` variables."""
        return cls(
            host=os.getenv("GHAT_DB_HOST", "localhost"),
            port=_int_env("GHAT_DB_PORT", 5432),
            username=os.getenv("GHAT_DB_USER", "root"),
            password=os.getenv("GHAT_DB_PASSWORD", "password"),
            database=os.getenv("GHAT_DB_NAME", "test_db"),
            sslmode=os.getenv("GHAT_DB_SSLMODE", "prefer"),
            schema_name=os.getenv("GHAT_DB_SCHEMA", "ghat"),
        )


@dataclass(frozen=True)
class IdentitySettings:
    """Which identity system this deployment uses, and where it lives.

    One deployment selects exactly one system and never switches. The mode is
    explicit (``GHAT_IDENTITY_MODE``) and defaults to ``static`` when nothing is
    configured. An OAuth issuer without an explicit mode is refused at startup:
    an issuer alone must not select a system behind the operator's back. A mode
    that contradicts the environment -- ``local``/``static`` while an OAuth
    issuer is configured, or ``agentplane`` without one -- is refused too,
    rather than silently resolved to one of the two.

    ``local`` mode reads the identity application's tables read-only through
    the ``GHAT_IDENTITY_*`` coordinates. Every unset coordinate falls back to
    the tracker's own database, and the schema defaults to ``public`` (the
    identity application's schema), not the tracker's ``ghat``.
    """

    mode: str = DEFAULT_IDENTITY_MODE
    #: The authorization server trusted in ``agentplane`` mode.
    oauth_issuer: str = ""
    #: The audience a JWT must carry, when the deployment configures one.
    oauth_audience: str = ""
    #: The browser cookie the local identity application writes.
    session_cookie: str = LOCAL_SESSION_COOKIE
    #: A named connection FQN for the identity database, instead of coordinates.
    connection: str = ""
    db_host: str = ""
    db_port: int = 0
    db_username: str = ""
    db_password: str = field(default="", repr=False)
    db_database: str = ""
    db_sslmode: str = ""
    #: The identity application's own schema. Empty means ``public``.
    db_schema: str = ""

    @classmethod
    def from_env(cls) -> IdentitySettings:
        """Build and validate the settings from ``GHAT_IDENTITY_*`` / ``GHAT_OAUTH_*``.

        Raises:
            ValueError: The mode is unknown, or names a system whose
                configuration is missing or contradicted by another system's.
        """
        issuer = (os.getenv("GHAT_OAUTH_ISSUER") or "").strip()
        selected = (os.getenv("GHAT_IDENTITY_MODE") or "").strip().lower()
        mode = selected or DEFAULT_IDENTITY_MODE
        if mode not in IDENTITY_MODES:
            raise ValueError(
                f"GHAT_IDENTITY_MODE={mode!r} is not a registered identity system; "
                f"choose one of: {', '.join(IDENTITY_MODES)}"
            )
        if issuer and not selected:
            raise ValueError(
                "GHAT_OAUTH_ISSUER is set but GHAT_IDENTITY_MODE is not; set "
                "GHAT_IDENTITY_MODE=agentplane explicitly (or unset the issuer)"
            )
        if mode == "agentplane" and not issuer:
            raise ValueError(
                "GHAT_IDENTITY_MODE=agentplane requires GHAT_OAUTH_ISSUER (the "
                "authorization server whose JWTs this deployment trusts)"
            )
        if mode != "agentplane" and issuer:
            raise ValueError(
                f"GHAT_IDENTITY_MODE={mode} conflicts with GHAT_OAUTH_ISSUER: "
                "one deployment selects exactly one identity system"
            )
        connection = (os.getenv("GHAT_IDENTITY_CONNECTION") or "").strip()
        host = (os.getenv("GHAT_IDENTITY_DB_HOST") or "").strip()
        if connection and host:
            raise ValueError(
                "GHAT_IDENTITY_CONNECTION and GHAT_IDENTITY_DB_HOST both name the "
                "identity database; set one of them"
            )
        return cls(
            mode=mode,
            oauth_issuer=issuer,
            oauth_audience=(os.getenv("GHAT_OAUTH_AUDIENCE") or "").strip(),
            session_cookie=(
                os.getenv("GHAT_IDENTITY_SESSION_COOKIE") or LOCAL_SESSION_COOKIE
            ).strip()
            or LOCAL_SESSION_COOKIE,
            connection=connection,
            db_host=host,
            db_port=_int_env("GHAT_IDENTITY_DB_PORT", 0),
            db_username=os.getenv("GHAT_IDENTITY_DB_USER", ""),
            db_password=os.getenv("GHAT_IDENTITY_DB_PASSWORD", ""),
            db_database=os.getenv("GHAT_IDENTITY_DB_NAME", ""),
            db_sslmode=os.getenv("GHAT_IDENTITY_DB_SSLMODE", ""),
            db_schema=(os.getenv("GHAT_IDENTITY_DB_SCHEMA") or "").strip(),
        )

    @property
    def is_local(self) -> bool:
        """Whether the local identity application is the selected system."""
        return self.mode == "local"

    def database_for(self, application: DatabaseSettings) -> DatabaseSettings:
        """The identity database coordinates, each unset value from *application*.

        The schema is the one exception: it defaults to ``public`` because the
        identity application owns its tables there, while the tracker keeps its
        own in ``ghat``. Reusing the tracker's search path would make every
        identity read look at the wrong schema.
        """
        return DatabaseSettings(
            host=self.db_host or application.host,
            port=self.db_port or application.port,
            username=self.db_username or application.username,
            password=self.db_password or application.password,
            database=self.db_database or application.database,
            sslmode=self.db_sslmode or application.sslmode,
            schema_name=self.db_schema or "public",
        )


@dataclass(frozen=True)
class PoolSettings:
    """Connection pool sizing."""

    min_size: int = 1
    max_size: int = 10

    @classmethod
    def from_env(cls) -> PoolSettings:
        """Build settings from the ``GHAT_POOL_*`` variables."""
        return cls(
            min_size=_int_env("GHAT_POOL_MIN", 1),
            max_size=_int_env("GHAT_POOL_MAX", 10),
        )


@dataclass(frozen=True)
class LogSettings:
    """Step-log capture.

    GitHub keeps a run's per-step log files for roughly an hour after the run
    finishes, then serves a flat archive instead. That hour is a *fetching*
    deadline, and the only thing this window controls: a log that was fetched is
    stored like any other row and never expires. It is a setting rather than a
    constant because it was measured, not documented, and because a deployment
    that cares about the storage cost can turn capture off entirely.
    """

    #: How long after completion a capture is still worth attempting.
    capture_window_minutes: int = 60
    #: Whether completed runs have their step files captured at all. Off means
    #: every log read uses the job-level fallback, which is the old behaviour.
    capture_enabled: bool = True
    #: How many times one capture may re-fetch the archive while steps that the
    #: job metadata says ran still have no file. GitHub writes those files
    #: asynchronously: a job's steps are final at completion, but the archive can
    #: lag by minutes, and nothing in the response says "not yet".
    capture_retry_attempts: int = 6
    #: Seconds between those attempts. Together with the attempt count this is
    #: the "wait for the archive to catch up" budget.
    capture_retry_delay_seconds: float = 60.0

    @classmethod
    def from_env(cls) -> LogSettings:
        """Build settings from the ``GHAT_LOG_*`` variables."""
        flag = os.getenv("GHAT_LOG_CAPTURE", "1").strip().lower()
        return cls(
            capture_window_minutes=_int_env("GHAT_LOG_CAPTURE_WINDOW_MINUTES", 60),
            capture_enabled=flag not in {"0", "false", "no", "off"},
            capture_retry_attempts=_int_env("GHAT_LOG_CAPTURE_RETRIES", 6),
            capture_retry_delay_seconds=_float_env("GHAT_LOG_CAPTURE_RETRY_DELAY_SECONDS", 60.0),
        )


@dataclass(frozen=True)
class CaptureSettings:
    """The persistent capture queue: who consumes it, and how hard it tries.

    This is deliberately separate from :class:`LogSettings`: the latter budgets
    a *read* that asked for logs (6 attempts, 60 seconds apart), while these
    numbers bound a background consumer whose work must never hold the webhook
    response. The queue is a table, so a failure here is retried by a lease
    rather than dropped and repaired only by a read.
    """

    #: Whether a process with a database starts the queue consumer at all. The
    #: webhook is the producer; any application may be the consumer, so this is
    #: a deployment choice, not a property of the webhook listener -- off by
    #: default, and exactly one process of a deployment turns it on.
    worker_enabled: bool = False
    #: How many jobs one process downloads at once.
    workers: int = 1
    #: A done row younger than this makes a new enqueue of the same target a
    #: no-op: the archive cannot have gained anything worth a second download.
    freshness_seconds: int = 900
    #: How many claims one row may take before it is dropped.
    max_attempts: int = 3
    #: Wall-clock budget of one download, enforced by the worker.
    timeout_seconds: float = 120.0
    #: How often a leased row renews its lease, and checks for cancellation.
    heartbeat_seconds: float = 15.0
    #: The instance name in ``lease_owner``. Empty means the host name.
    instance_id: str = ""
    #: Retries inside one archive download (distinct from :attr:`max_attempts`,
    #: which counts claims of the queue row).
    retries: int = 3
    #: Seconds between those retries.
    retry_delay_seconds: float = 5.0
    #: How many days a finished queue row is kept before the retention sweep
    #: deletes it. The queue is a working set, not a history: the captured logs
    #: and the delivery ledger are the durable records.
    retention_days: int = 7

    @classmethod
    def from_env(cls) -> CaptureSettings:
        """Build settings from the ``GHAT_CAPTURE_*`` and ``GHAT_INSTANCE_ID`` variables."""
        return cls(
            worker_enabled=_bool_env("GHAT_CAPTURE_WORKER_ENABLED", False),
            workers=max(1, _int_env("GHAT_CAPTURE_WORKERS", 1)),
            freshness_seconds=max(0, _int_env("GHAT_CAPTURE_FRESHNESS_SECONDS", 900)),
            max_attempts=max(1, _int_env("GHAT_CAPTURE_MAX_ATTEMPTS", 3)),
            timeout_seconds=max(1.0, _float_env("GHAT_CAPTURE_TIMEOUT_SECONDS", 120.0)),
            heartbeat_seconds=max(0.1, _float_env("GHAT_CAPTURE_HEARTBEAT_SECONDS", 15.0)),
            instance_id=os.getenv("GHAT_INSTANCE_ID", ""),
            retries=max(1, _int_env("GHAT_CAPTURE_WEBHOOK_RETRIES", 3)),
            retry_delay_seconds=max(
                0.0, _float_env("GHAT_CAPTURE_WEBHOOK_RETRY_DELAY_SECONDS", 5.0)
            ),
            retention_days=max(0, _int_env("GHAT_CAPTURE_RETENTION_DAYS", 7)),
        )


@dataclass(frozen=True)
class AuthSettings:
    """Authorization snapshot and webhook body limits.

    The snapshot is a read model: every webhook secret is loaded in one batch
    and refreshed lazily after ``cache_ttl_seconds``. Zero disables the cache
    and falls back to the per-request lookup the service used before it.
    """

    #: How long one snapshot may serve before a request refreshes it. Zero
    #: disables the cache entirely.
    cache_ttl_seconds: float = 30.0
    #: Upper bound on cached repositories; exceeding it is reported, not hidden.
    cache_max_entries: int = 50_000
    #: How long a failed refresh waits before another request may retry it.
    cache_refresh_backoff_seconds: float = 5.0
    #: GitHub caps a delivery payload around 25 MB; the receiver refuses larger.
    webhook_max_body_bytes: int = 25 * 1024 * 1024
    #: How long reading one delivery body may take before the request is refused.
    webhook_read_timeout_seconds: float = 10.0

    @classmethod
    def from_env(cls) -> AuthSettings:
        """Build settings from the ``GHAT_AUTH_*`` and ``GHAT_WEBHOOK_*`` variables."""
        return cls(
            cache_ttl_seconds=_float_env("GHAT_AUTH_CACHE_TTL_SECONDS", 30.0),
            cache_max_entries=_int_env("GHAT_AUTH_CACHE_MAX_ENTRIES", 50_000),
            cache_refresh_backoff_seconds=_float_env(
                "GHAT_AUTH_CACHE_REFRESH_BACKOFF_SECONDS", 5.0
            ),
            webhook_max_body_bytes=_int_env("GHAT_WEBHOOK_MAX_BODY_BYTES", 25 * 1024 * 1024),
            webhook_read_timeout_seconds=_float_env("GHAT_WEBHOOK_READ_TIMEOUT_SECONDS", 10.0),
        )


@dataclass(frozen=True)
class ServiceSettings:
    """Endpoint and secret settings."""

    rest_host: str = "0.0.0.0"
    rest_port: int = 8000
    mcp_host: str = "0.0.0.0"
    mcp_port: int = 8001
    #: Serve MCP over the stateful 2025-era transport instead of the default
    #: stateless 2026-07-28 one. Only a stateful session has a back channel, so
    #: this is what lets a host really present a delegated link
    #: (``elicitation/create``) instead of the tool returning the URL. Off by
    #: default: the stateful mode keeps sessions in this process, which changes
    #: the deployment shape (see README).
    mcp_backchannel: bool = False
    #: How long a stateful MCP session survives without an HTTP request. It must
    #: outlast the longest tool call a client leaves waiting on a person --
    #: ``delegated_wait`` above all -- or the session (and with it the back
    #: channel) is discarded mid-call. Only read when ``mcp_backchannel`` is on.
    mcp_session_idle_timeout: float = 1800.0
    webhook_host: str = "0.0.0.0"
    webhook_port: int = 18080
    #: The browser-facing surface: delegated confirmation pages and the
    #: capture-queue console. Its own listener because its credential is a
    #: session cookie, not the REST bearer.
    web_host: str = "0.0.0.0"
    web_port: int = 8002
    #: Where that surface is reachable, so an MCP process can build a link to it.
    #: Empty means the delegated tools are not offered: a link nobody can open
    #: is worse than no link.
    delegated_web_url: str = ""
    #: Where an anonymous browser is sent to sign in (the user app's
    #: ``/auth/continue``). Empty keeps anonymous pages anonymous.
    login_url: str = ""
    #: Base URL the shared webui stylesheets are linked from (a CDN or reverse
    #: proxy in front of ``/static/webui``). Empty means this application serves
    #: them itself, which is the offline-first default.
    web_asset_base_url: str = ""
    #: Shared secret for user-app to push local enable/disable changes.
    directory_sync_token: str = field(default="", repr=False)
    api_key: str = field(default="", repr=False)
    webhook_url: str = ""
    #: TLS material for the webhook listener. GitHub requires an https callback
    #: URL with a publicly trusted certificate, so the receiver terminates TLS
    #: itself: a full-chain PEM (leaf first, then intermediates) plus its private
    #: key. Empty means plain HTTP, which GitHub refuses to register.
    webhook_ssl_certfile: str = ""
    webhook_ssl_keyfile: str = ""
    #: TLS material for the REST listener. Empty means plain HTTP, which is what
    #: a deployment that only exposes the webhook wants.
    rest_ssl_certfile: str = ""
    rest_ssl_keyfile: str = ""
    #: TLS material for the MCP listener, same reasoning.
    mcp_ssl_certfile: str = ""
    mcp_ssl_keyfile: str = ""
    #: TLS material for the browser-facing Web listener. A session cookie and
    #: a confirmation page are as sensitive as the other surfaces, and a host
    #: serving HSTS must not leave one plain-HTTP port behind.
    web_ssl_certfile: str = ""
    web_ssl_keyfile: str = ""
    #: Certificate-checking options. Every one of them defaults to "no opinion",
    #: because the checks they enable are *advisory*: a certificate nobody
    #: verified is uvicorn's business at bind time, and this service's job is to
    #: say why a moment earlier, in words an operator can act on.
    #:
    #: The hostname the certificate is expected to cover. Empty means "look at
    #: the URLs the deployment already names, and check nothing if there are
    #: none" -- never a guess at a hostname.
    webhook_ssl_hostname: str = ""
    #: An extra trust anchor, for a private CA whose root is not in the system
    #: store. Chain verification without one checks against the system trust
    #: store alone.
    webhook_ssl_cafile: str = ""
    #: A certificate revocation list, as a local file. Given, it is consulted;
    #: revocation stays a local check, so startup adds no network round trip.
    webhook_ssl_crlfile: str = ""
    #: How many days before expiry a certificate is called out. 30 is long
    #: enough to renew on a normal schedule and short enough to be worth a
    #: warning.
    webhook_ssl_expiry_warn_days: int = 30
    #: Whether to ask an OCSP responder about revocation. Off by default: it is
    #: the one check that reaches the network from the startup path, and a slow
    #: or unreachable responder would add uncertainty to a boot that otherwise
    #: has none.
    webhook_ssl_check_ocsp: bool = False
    default_events: list[str] = field(default_factory=lambda: ["workflow_run", "workflow_job"])
    log_level: str = "INFO"
    #: Upper bound on one ``wait_for_run`` or ``wait_for_job`` call, in seconds.
    #: The cap used to be a hard 50s, derived from the ~60s ceiling of the MCP
    #: clients that existed then; a client that sets a longer execution timeout
    #: (OpenCode's default is 12 hours) can now carry a 5-10 minute CI run in one
    #: call instead of ten. It stays configurable because raising it is only safe
    #: while the *client* tolerates a long request.
    wait_max_seconds: float = 300.0
    #: Alias of the fine-grained PAT the whole process uses. The credential is
    #: resolved once at startup and handed to every controller, so rotating it
    #: requires a restart; an empty/unregistered name leaves the controllers
    #: resolving per repository as before. The compose file sources this from
    #: ``GHAT_BOOTSTRAP_PAT_NAME`` so the first-boot script and the runtime
    #: cannot name different rows.
    pat_name: str = "default"

    @classmethod
    def from_env(cls) -> ServiceSettings:
        """Build settings from the ``GHAT_*`` variables."""
        events = os.getenv("GHAT_DEFAULT_EVENTS", "")
        return cls(
            rest_host=os.getenv("GHAT_REST_HOST", "0.0.0.0"),
            rest_port=_int_env("GHAT_REST_PORT", 8000),
            mcp_host=os.getenv("GHAT_MCP_HOST", "0.0.0.0"),
            mcp_port=_int_env("GHAT_MCP_PORT", 8001),
            mcp_backchannel=_bool_env("GHAT_MCP_BACKCHANNEL", False),
            mcp_session_idle_timeout=_float_env("GHAT_MCP_SESSION_IDLE_TIMEOUT", 1800.0),
            webhook_host=os.getenv("GHAT_WEBHOOK_HOST", "0.0.0.0"),
            webhook_port=_int_env("GHAT_WEBHOOK_PORT", 18080),
            web_host=os.getenv("GHAT_WEB_HOST", "0.0.0.0"),
            web_port=_int_env("GHAT_WEB_PORT", 8002),
            delegated_web_url=os.getenv("GHAT_DELEGATED_WEB_URL", ""),
            login_url=os.getenv("GHAT_LOGIN_URL", ""),
            web_asset_base_url=os.getenv("GHAT_WEB_ASSET_BASE_URL", ""),
            directory_sync_token=os.getenv("GHAT_DIRECTORY_SYNC_TOKEN", ""),
            api_key=os.getenv("GHAT_API_KEY", ""),
            webhook_url=os.getenv("GHAT_WEBHOOK_URL", ""),
            webhook_ssl_certfile=os.getenv("GHAT_WEBHOOK_SSL_CERTFILE", ""),
            webhook_ssl_keyfile=os.getenv("GHAT_WEBHOOK_SSL_KEYFILE", ""),
            rest_ssl_certfile=os.getenv("GHAT_REST_SSL_CERTFILE", ""),
            rest_ssl_keyfile=os.getenv("GHAT_REST_SSL_KEYFILE", ""),
            mcp_ssl_certfile=os.getenv("GHAT_MCP_SSL_CERTFILE", ""),
            mcp_ssl_keyfile=os.getenv("GHAT_MCP_SSL_KEYFILE", ""),
            web_ssl_certfile=os.getenv("GHAT_WEB_SSL_CERTFILE", ""),
            web_ssl_keyfile=os.getenv("GHAT_WEB_SSL_KEYFILE", ""),
            webhook_ssl_hostname=os.getenv("GHAT_WEBHOOK_SSL_HOSTNAME", ""),
            webhook_ssl_cafile=os.getenv("GHAT_WEBHOOK_SSL_CAFILE", ""),
            webhook_ssl_crlfile=os.getenv("GHAT_WEBHOOK_SSL_CRLFILE", ""),
            webhook_ssl_expiry_warn_days=_int_env("GHAT_WEBHOOK_SSL_EXPIRY_WARN_DAYS", 30),
            webhook_ssl_check_ocsp=_bool_env("GHAT_WEBHOOK_SSL_CHECK_OCSP", False),
            default_events=(
                [e.strip() for e in events.split(",") if e.strip()]
                if events
                else ["workflow_run", "workflow_job"]
            ),
            log_level=os.getenv("GHAT_LOG_LEVEL", "INFO"),
            wait_max_seconds=_float_env("GHAT_WAIT_MAX_SECONDS", 300.0),
            pat_name=os.getenv("GHAT_PAT_NAME", "default"),
        )


@dataclass(frozen=True)
class Settings:
    """All service settings, assembled once per process."""

    database: DatabaseSettings = field(default_factory=DatabaseSettings.from_env)
    identity: IdentitySettings = field(default_factory=IdentitySettings.from_env)
    pool: PoolSettings = field(default_factory=PoolSettings.from_env)
    service: ServiceSettings = field(default_factory=ServiceSettings.from_env)
    logs: LogSettings = field(default_factory=LogSettings.from_env)
    capture: CaptureSettings = field(default_factory=CaptureSettings.from_env)
    auth: AuthSettings = field(default_factory=AuthSettings.from_env)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the cached settings instance for this process."""
    _load_dotenv()
    return Settings()
