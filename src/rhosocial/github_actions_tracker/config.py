# src/rhosocial/github_actions_tracker/config.py
"""Service configuration.

Settings are read once per process from environment variables; every module
that needs a value goes through :func:`get_settings` instead of reading
``os.environ`` itself, so the vocabulary of variables lives in exactly one
place.

The identity block is the exception that proves the rule:
:class:`IdentitySettings` is one object because every application of this
organisation reads the same canonical names (``<APP>_IDENTITY_SYSTEM``,
``<APP>_IDENTITY_OAUTH_*``, ``<APP>_IDENTITY_RESOURCE``, ``<APP>_PUBLIC_URL``),
and a deployment that still exports one of the previous spellings must be
understood without a second resolution path.

The database defaults match the ``postgres_18`` scenario of
``python-activerecord-postgres/tests/config/postgres_scenarios.yaml``.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from functools import lru_cache
from pathlib import Path
from typing import ClassVar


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


class ConfigurationError(ValueError):
    """The environment describes a deployment that cannot exist."""


@dataclass(frozen=True)
class BuildSettings:
    """The stamp the image build wrote into the environment.

    Nothing here is required. A checkout running under ``pytest``, or an image
    built by hand without the build arguments, reports ``None`` for every field,
    and every surface shows the null rather than inventing a value -- "not
    stamped" is an answer, and a fabricated one is not.

    ``__version__`` is a source-tree constant, so every image of a commit answers
    the same thing for as long as the version is not bumped; these three facts
    are what answer "is the deployment the commit I pushed ten minutes ago?".
    """

    #: The commit the image was built from, as passed by the publishing workflow.
    REVISION_ENV: ClassVar[str] = "GHAT_BUILD_REVISION"
    #: The CI build number (the publishing workflow's run number).
    NUMBER_ENV: ClassVar[str] = "GHAT_BUILD_NUMBER"
    #: When the image was built, ISO 8601 UTC.
    BUILT_AT_ENV: ClassVar[str] = "GHAT_BUILD_BUILT_AT"

    revision: str | None = None
    number: str | None = None
    built_at: str | None = None

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> BuildSettings:
        """Read the stamp from the ``GHAT_BUILD_*`` variables."""
        values = os.environ if environ is None else environ
        return cls(
            revision=cls.clean(values.get(cls.REVISION_ENV)),
            number=cls.clean(values.get(cls.NUMBER_ENV)),
            built_at=cls.clean(values.get(cls.BUILT_AT_ENV)),
        )

    @staticmethod
    def clean(value: str | None) -> str | None:
        """Empty and whitespace-only values are not a build stamp."""
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class IdentitySystem(str, Enum):
    """The identity system a deployment selected for its whole lifetime.

    ``agentplane`` verifies a short-lived JWT locally against the issuer's
    cached JWKS; ``local`` compares the static operator key. A deployment
    selects exactly one, and no request ever selects it again.
    """

    AGENTPLANE = "agentplane"
    LOCAL = "local"

    @classmethod
    def parse(cls, value: str) -> IdentitySystem:
        """The member a deployment named, refused unless it is registered."""
        selected = (value or "").strip().lower()
        try:
            return cls(selected)
        except ValueError as exc:
            allowed = ", ".join(member.value for member in cls)
            raise ConfigurationError(
                f"GHAT_IDENTITY_SYSTEM={value!r} is not a registered identity "
                f"system; choose one of: {allowed}"
            ) from exc


@dataclass(frozen=True)
class IdentitySettings:
    """The canonical identity block, and the one place its names are read.

    Canonical names (the same block every application of the organisation
    publishes, prefix aside):

    ``GHAT_IDENTITY_SYSTEM``
        ``agentplane`` or ``local``. Unset is inferred from what the deployment
        configured -- an issuer means ``agentplane``, anything else ``local`` --
        which is what keeps a deployment that has not adopted the selector yet
        working unchanged.
    ``GHAT_IDENTITY_OAUTH_ISSUER``
        The authorization server whose signatures are trusted.
    ``GHAT_IDENTITY_OAUTH_AUDIENCE``
        The ``aud`` a token must carry. Default ``ghat``, the id the issuer
        binds to this application.
    ``GHAT_IDENTITY_OAUTH_JWKS_URI``
        Where the issuer publishes its keys. Default issuer +
        ``/protocol/openid-connect/certs``, the Keycloak layout.
    ``GHAT_IDENTITY_RESOURCE``
        This surface's RFC 8707 identifier. Default ``<public_url>/mcp`` for the
        MCP surface, the bare public URL elsewhere.
    ``GHAT_PUBLIC_URL``
        The deployment's own name for this host.
    ``GHAT_ACCESS_COOKIE``
        The cookie the user-facing app sets with the Keycloak access token and
        this service's browser surface reads. Default ``RHOSOCIAL_ACCESS``, the
        name the user app publishes.

    Deprecated aliases (kept for one release, mapped here and nowhere else):

    ``GHAT_OAUTH_ISSUER``, ``GHAT_OAUTH_AUDIENCE``, ``GHAT_RESOURCE_URL`` and
    ``GHAT_PUBLIC_BASE_URL``. **A canonical name wins** whenever it holds a
    non-empty value; an empty canonical value counts as unset, so a deployment
    that exports the canonical name as a blank placeholder and the alias with a
    value still works.

    Three runtime modes follow from this object, not from separate flags:

    1. ``agentplane`` -- OAuth; the operator key is not consulted at all;
    2. ``local`` with ``GHAT_API_KEY`` set -- the static operator key;
    3. ``local`` with no key -- the unauthenticated development fallback.
    """

    #: Canonical names.
    SYSTEM_ENV: ClassVar[str] = "GHAT_IDENTITY_SYSTEM"
    ISSUER_ENV: ClassVar[str] = "GHAT_IDENTITY_OAUTH_ISSUER"
    AUDIENCE_ENV: ClassVar[str] = "GHAT_IDENTITY_OAUTH_AUDIENCE"
    JWKS_URI_ENV: ClassVar[str] = "GHAT_IDENTITY_OAUTH_JWKS_URI"
    RESOURCE_ENV: ClassVar[str] = "GHAT_IDENTITY_RESOURCE"
    PUBLIC_URL_ENV: ClassVar[str] = "GHAT_PUBLIC_URL"
    #: The browser session cookie this service reads (set by the user app).
    ACCESS_COOKIE_ENV: ClassVar[str] = "GHAT_ACCESS_COOKIE"
    #: The static operator key, read only in ``local`` mode.
    OPERATOR_KEY_ENV: ClassVar[str] = "GHAT_API_KEY"
    #: Deprecated aliases, canonical name first in every lookup below.
    ISSUER_ALIASES: ClassVar[tuple[str, ...]] = ("GHAT_OAUTH_ISSUER",)
    AUDIENCE_ALIASES: ClassVar[tuple[str, ...]] = ("GHAT_OAUTH_AUDIENCE",)
    RESOURCE_ALIASES: ClassVar[tuple[str, ...]] = ("GHAT_RESOURCE_URL",)
    PUBLIC_URL_ALIASES: ClassVar[tuple[str, ...]] = ("GHAT_PUBLIC_BASE_URL",)
    #: The audience id the central issuer binds to this application.
    DEFAULT_AUDIENCE: ClassVar[str] = "ghat"
    #: Keycloak's key publication path, below the realm issuer.
    JWKS_PATH: ClassVar[str] = "/protocol/openid-connect/certs"
    #: Where the MCP endpoint is mounted; the default resource appends it.
    MCP_PATH: ClassVar[str] = "/mcp"
    #: The cookie name the user-facing app publishes today.
    DEFAULT_ACCESS_COOKIE: ClassVar[str] = "RHOSOCIAL_ACCESS"

    system: IdentitySystem = IdentitySystem.LOCAL
    issuer: str = ""
    audience: str = DEFAULT_AUDIENCE
    jwks_uri: str = ""
    resource: str = ""
    public_url: str = ""
    #: The session cookie this service's pages read; set by the user app.
    access_cookie: str = DEFAULT_ACCESS_COOKIE
    #: Resolved only in ``local`` mode; always empty under ``agentplane``.
    operator_key: str = ""

    def __post_init__(self) -> None:
        system = (
            self.system
            if isinstance(self.system, IdentitySystem)
            else IdentitySystem.parse(str(self.system))
        )
        object.__setattr__(self, "system", system)
        object.__setattr__(self, "issuer", self.issuer.strip().rstrip("/"))
        object.__setattr__(self, "audience", self.audience.strip() or self.DEFAULT_AUDIENCE)
        object.__setattr__(self, "jwks_uri", self.jwks_uri.strip())
        object.__setattr__(self, "resource", self.resource.strip().rstrip("/"))
        object.__setattr__(self, "public_url", self.public_url.strip().rstrip("/"))
        object.__setattr__(
            self,
            "access_cookie",
            self.access_cookie.strip() or self.DEFAULT_ACCESS_COOKIE,
        )
        if system is IdentitySystem.AGENTPLANE:
            if not self.issuer:
                raise ConfigurationError(
                    f"{self.SYSTEM_ENV}={system.value} needs {self.ISSUER_ENV}"
                )
            if not self.surface_resource:
                raise ConfigurationError(
                    f"{self.SYSTEM_ENV}={system.value} needs {self.RESOURCE_ENV} "
                    f"(or {self.PUBLIC_URL_ENV})"
                )
            # One deployment selects exactly one identity system: the static key
            # is neither a fallback nor something to compare against later.
            object.__setattr__(self, "operator_key", "")
        else:
            # ``local`` trusts no issuer, so it keeps no OAuth coordinate around:
            # a value nobody verified is exactly what a later request would fall
            # back to by accident.
            object.__setattr__(self, "issuer", "")
            object.__setattr__(self, "jwks_uri", "")
        if not self.jwks_uri and self.issuer:
            object.__setattr__(self, "jwks_uri", self.issuer + self.JWKS_PATH)

    @property
    def uses_oauth(self) -> bool:
        """Whether tokens are verified locally against the issuer's JWKS."""
        return self.system is IdentitySystem.AGENTPLANE

    @property
    def surface_resource(self) -> str:
        """The RFC 8707 identifier: declared, else ``<public_url>/mcp``."""
        if self.resource:
            return self.resource
        if self.public_url:
            return self.public_url + self.MCP_PATH
        return ""

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> IdentitySettings:
        """Read the block, canonical names first, aliases second."""
        values = os.environ if environ is None else environ
        issuer = cls.lookup(values, (cls.ISSUER_ENV, *cls.ISSUER_ALIASES))
        declared = cls.lookup(values, (cls.SYSTEM_ENV,))
        system = IdentitySystem.parse(declared) if declared else cls.infer_system(issuer)
        return cls(
            system=system,
            issuer=issuer,
            audience=cls.lookup(values, (cls.AUDIENCE_ENV, *cls.AUDIENCE_ALIASES)),
            jwks_uri=cls.lookup(values, (cls.JWKS_URI_ENV,)),
            resource=cls.lookup(values, (cls.RESOURCE_ENV, *cls.RESOURCE_ALIASES)),
            public_url=cls.lookup(values, (cls.PUBLIC_URL_ENV, *cls.PUBLIC_URL_ALIASES)),
            access_cookie=cls.lookup(values, (cls.ACCESS_COOKIE_ENV,)),
            operator_key=(
                cls.lookup(values, (cls.OPERATOR_KEY_ENV,))
                if system is IdentitySystem.LOCAL
                else ""
            ),
        )

    @classmethod
    def infer_system(cls, issuer: str) -> IdentitySystem:
        """The system an unset selector implies.

        ``agentplane`` is what a deployment that already trusts an issuer means;
        everything else is ``local``, and no key on top of it is the
        unauthenticated development fallback.
        """
        return IdentitySystem.AGENTPLANE if issuer else IdentitySystem.LOCAL

    @staticmethod
    def lookup(values: Mapping[str, str], names: tuple[str, ...]) -> str:
        """The first non-empty value among *names*, canonical name first."""
        for name in names:
            raw = (values.get(name) or "").strip()
            if raw:
                return raw
        return ""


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
class StepUpSettings:
    """The evidence a sensitive decision needs, and where to renew it.

    :func:`~rhosocial.github_actions_tracker.agentplane_app.require_step_up`
    compares the verified access token's ``auth_time`` and ``acr`` against this
    block, and sends a session that no longer qualifies to the issuer's
    re-authentication page. How recent "recent" is, and which authentication
    context counts as strong, are deployment coordinates: a bank wants 60
    seconds and ``gold``, a homelab wants 300 and nothing.
    """

    #: ``GHAT_DELEGATED_STEP_UP_MAX_AGE``: how old the token's ``auth_time`` may
    #: be, in seconds, for a decision that changes something.
    max_age_seconds: int = 300
    #: ``GHAT_DELEGATED_STEP_UP_ACR``: the ``acr`` the token must carry, e.g. an
    #: MFA context. Empty accepts any authentication context.
    required_acr: str = ""
    #: ``GHAT_STEP_UP_URL``: where a session that must re-authenticate is sent.
    #: Empty derives it from the login URL (``/auth/continue`` ->
    #: ``/auth/step-up``), which is the user app's own layout.
    url: str = ""

    @classmethod
    def from_env(cls) -> StepUpSettings:
        """Build settings from the ``GHAT_DELEGATED_STEP_UP_*`` and
        ``GHAT_STEP_UP_URL`` variables."""
        return cls(
            max_age_seconds=_int_env("GHAT_DELEGATED_STEP_UP_MAX_AGE", 300),
            required_acr=os.getenv("GHAT_DELEGATED_STEP_UP_ACR", ""),
            url=os.getenv("GHAT_STEP_UP_URL", ""),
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
    directory_sync_token: str = ""
    api_key: str = ""
    webhook_url: str = ""
    #: The ambient GitHub token the two ``python -m`` debug entry points fall
    #: back on when no ``--token`` is given (``GITHUB_FINE_GRAINED_TOKEN``).
    #: No request path reads it: it exists so a debugging command does not have
    #: to reach for the environment itself.
    debug_github_token: str = ""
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
            debug_github_token=os.getenv("GITHUB_FINE_GRAINED_TOKEN", ""),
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

    identity: IdentitySettings = field(default_factory=IdentitySettings.from_env)
    database: DatabaseSettings = field(default_factory=DatabaseSettings.from_env)
    pool: PoolSettings = field(default_factory=PoolSettings.from_env)
    service: ServiceSettings = field(default_factory=ServiceSettings.from_env)
    logs: LogSettings = field(default_factory=LogSettings.from_env)
    capture: CaptureSettings = field(default_factory=CaptureSettings.from_env)
    auth: AuthSettings = field(default_factory=AuthSettings.from_env)
    step_up: StepUpSettings = field(default_factory=StepUpSettings.from_env)
    build: BuildSettings = field(default_factory=BuildSettings.from_env)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the cached settings instance for this process."""
    _load_dotenv()
    return Settings()
