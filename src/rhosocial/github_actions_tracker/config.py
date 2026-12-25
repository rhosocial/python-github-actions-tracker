# src/rhosocial/github_actions_tracker/config.py
"""Service configuration.

Settings are read once per process from environment variables; every module
that needs a value goes through :func:`get_settings` instead of reading
``os.environ`` itself, so the vocabulary of variables lives in exactly one
place.

Names are owned by the platform: every variable is ``<BRAND>_GHAT_<FIELD>``,
and the brand is the one segment a deployment supplies -- ``APP_BRAND``,
``RHOSOCIAL`` when it says nothing. :class:`Brand` is the only reader of that
bootstrap name and the only composer of the names built from it, so a
deployment running as ``ACME`` reads ``ACME_GHAT_ACCESS_COOKIE`` without
patching code, while one that says nothing keeps the names and the defaults it
always had.

A rename ships the pre-brand spelling (``GHAT_<FIELD>``) as an alias for one
release. The composed name wins whenever it holds a non-empty value, an empty
value counts as unset, and the alias is read in :class:`Environment` and
nowhere else. The identity block keeps the older spellings it had already
deprecated in that same chain, so there is one resolution path, not a second
one.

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


@dataclass(frozen=True)
class Brand:
    """The ``<BRAND>`` segment of every variable this service reads.

    One bootstrap variable names it (``APP_BRAND``, default ``RHOSOCIAL``) and
    everything else is composed from it, which is what lets a deployer run under
    their own brand without patching code. A brand is deployment-wide: every
    service must see the same ``APP_BRAND``, otherwise the identity block and
    the cookie overrides stop matching between them. Cookie *names* themselves
    are values shared by every service and do not follow the brand (see
    :meth:`cookie`).
    """

    #: The bootstrap variable. It is the only environment name spelled here.
    ENV: ClassVar[str] = "APP_BRAND"
    #: What an unset ``APP_BRAND`` means -- the namespace of every default.
    DEFAULT: ClassVar[str] = "RHOSOCIAL"
    #: The application segment the platform assigns to this service.
    APP: ClassVar[str] = "GHAT"

    name: str = DEFAULT

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", self.name.strip().upper() or self.DEFAULT)

    @classmethod
    def current(cls, environ: Mapping[str, str] | None = None) -> Brand:
        """The brand this deployment runs under."""
        values = os.environ if environ is None else environ
        return cls(values.get(cls.ENV) or cls.DEFAULT)

    def variable(self, field: str) -> str:
        """``<BRAND>_GHAT_<FIELD>``: the name a deployment reads today."""
        return f"{self.name}_{self.APP}_{field}"

    def legacy(self, field: str) -> str:
        """``GHAT_<FIELD>``: the spelling the previous release read."""
        return f"{self.APP}_{field}"

    def names(self, field: str) -> tuple[str, ...]:
        """The composed name first, then the pre-brand spelling."""
        return (self.variable(field), self.legacy(field))

    def cookie(self, suffix: str) -> str:
        """``RHOSOCIAL_<SUFFIX>``: a browser cookie every service must agree on.

        A cookie *name* is a value, not this service's private spelling: the
        user app, the console and this one set and read the same ``RHOSOCIAL_
        ACCESS``, so it stays fixed under a custom brand. Only the environment
        variable names are composed (``<BRAND>_GHAT_ACCESS_COOKIE``).
        """
        return f"{self.DEFAULT}_{suffix}"


class ComposedName:
    """A settings name, composed from the brand when it is read.

    Declaring ``SYSTEM_ENV = ComposedName(SYSTEM_FIELD)`` keeps the list of
    fields in the class body -- where it documents the block -- while the class
    attribute answers with the name this deployment reads today. A class body
    therefore never holds a name only the default brand could use, and a
    message naming the variable an operator must set names the right one.
    """

    def __init__(self, field_or_suffix: str, *, cookie: bool = False) -> None:
        self.name = field_or_suffix
        self.cookie = cookie

    def names(self) -> tuple[str, ...]:
        """The composed name first, then the pre-brand spelling."""
        brand = Brand.current()
        if self.cookie:
            return (brand.cookie(self.name),)
        return brand.names(self.name)

    def __get__(self, instance: object, owner: type | None = None) -> str:
        return self.names()[0]


class Environment:
    """The typed reader behind one brand.

    Every read resolves the composed name and its one-release alias the same
    way: a non-empty composed value wins, an empty one counts as unset, and the
    alias answers when the composed name is empty or absent. Integer, float,
    flag and list fields parse from that same resolution, so a deployment's
    whole vocabulary is read through this one object.

    The ``field`` here is the part after the application segment (``DB_HOST``
    for ``<BRAND>_GHAT_DB_HOST``); passing a whole name would compose it twice.
    """

    def __init__(self, brand: Brand, values: Mapping[str, str]) -> None:
        self.brand = brand
        self.values = values

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> Environment:
        """Read from *environ*, or from this process's environment."""
        values = os.environ if environ is None else environ
        return cls(Brand.current(values), values)

    def names(self, field: str) -> tuple[str, ...]:
        """The names this field resolves through, composed name first."""
        return self.brand.names(field)

    def first(self, field: str, *others: str) -> str:
        """The first non-empty value: composed name, alias, then *others*.

        A value made only of whitespace counts as unset, exactly as an empty
        one does; the value itself is returned as the deployment wrote it,
        because a secret may legitimately end in a space.
        """
        for name in (*self.names(field), *others):
            raw = self.values.get(name)
            if raw is not None and raw.strip():
                return raw
        return ""

    def text(self, field: str, default: str = "") -> str:
        """A string value, or *default* when every spelling is empty."""
        return self.first(field) or default

    def integer(self, field: str, default: int) -> int:
        """An integer value, or *default* when empty or unparsable."""
        raw = self.first(field)
        if not raw:
            return default
        try:
            return int(raw)
        except ValueError:
            return default

    def number(self, field: str, default: float) -> float:
        """A float value, or *default* when empty or unparsable."""
        raw = self.first(field)
        if not raw:
            return default
        try:
            return float(raw)
        except ValueError:
            return default

    def flag(self, field: str, default: bool) -> bool:
        """A boolean value, only from the spellings a shell actually sees.

        ``1`` / ``true`` / ``yes`` / ``on`` mean true, ``0`` / ``false`` /
        ``no`` / ``off`` mean false, and anything else keeps the default. A
        variable nobody set and a variable set to a typo must not silently become
        opposite answers, so a value that means nothing falls back rather than
        guessing.
        """
        raw = self.first(field).strip().lower()
        if raw in ("1", "true", "yes", "on"):
            return True
        if raw in ("0", "false", "no", "off"):
            return False
        return default

    def items(self, field: str) -> tuple[str, ...]:
        """A comma-separated value, as a tuple without empty entries."""
        return tuple(item.strip() for item in self.first(field).split(",") if item.strip())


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

    #: The field segments; each name read is ``<BRAND>_GHAT_<field>``.
    REVISION_FIELD: ClassVar[str] = "BUILD_REVISION"
    #: The commit the image was built from, as passed by the publishing workflow.
    REVISION_ENV = ComposedName(REVISION_FIELD)
    NUMBER_FIELD: ClassVar[str] = "BUILD_NUMBER"
    #: The CI build number (the publishing workflow's run number).
    NUMBER_ENV = ComposedName(NUMBER_FIELD)
    BUILT_AT_FIELD: ClassVar[str] = "BUILD_BUILT_AT"
    #: When the image was built, ISO 8601 UTC.
    BUILT_AT_ENV = ComposedName(BUILT_AT_FIELD)

    revision: str | None = None
    number: str | None = None
    built_at: str | None = None

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> BuildSettings:
        """Read the stamp from the ``BUILD_*`` fields."""
        env = Environment.from_env(environ)
        return cls(
            revision=cls.clean(env.first(cls.REVISION_FIELD)),
            number=cls.clean(env.first(cls.NUMBER_FIELD)),
            built_at=cls.clean(env.first(cls.BUILT_AT_FIELD)),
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
    cached JWKS; ``local`` runs the standalone identity (a signed browser
    session and opaque local tokens). A deployment selects exactly one, and
    no request ever selects it again.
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
            name = Brand.current().variable(IdentitySettings.SYSTEM_FIELD)
            raise ConfigurationError(
                f"{name}={value!r} is not a registered identity "
                f"system; choose one of: {allowed}"
            ) from exc


@dataclass(frozen=True)
class IdentitySettings:
    """The canonical identity block, and the one place its names are read.

    Canonical names (the same block every application of the organisation
    publishes, prefix aside):

    ``IDENTITY_SYSTEM``
        ``agentplane`` or ``local``. Unset is inferred from what the deployment
        configured -- an issuer means ``agentplane``, anything else ``local`` --
        which is what keeps a deployment that has not adopted the selector yet
        working unchanged.
    ``IDENTITY_OAUTH_ISSUER``
        The authorization server whose signatures are trusted.
    ``IDENTITY_OAUTH_AUDIENCE``
        The ``aud`` a token must carry. Default ``ghat``, the id the issuer
        binds to this application.
    ``IDENTITY_OAUTH_JWKS_URI``
        Where the issuer publishes its keys. Default issuer +
        ``/protocol/openid-connect/certs``, the Keycloak layout.
    ``IDENTITY_RESOURCE``
        This surface's RFC 8707 identifier. Default ``<public_url>/mcp`` for the
        MCP surface, the bare public URL elsewhere.
    ``PUBLIC_URL``
        The deployment's own name for this host.
    ``ACCESS_COOKIE``
        The cookie the user-facing app sets with the Keycloak access token and
        this service's browser surface reads. Default ``RHOSOCIAL_ACCESS`` --
        a cookie *name* every service of this organisation shares, so it does
        not follow the brand; only the variable that overrides it does.

    Each of those is read as ``<BRAND>_GHAT_<field>``. Deprecated aliases (kept
    for one release, mapped in :class:`Environment` and nowhere else) are the
    pre-brand spelling of each field and the even older names:

    ``GHAT_IDENTITY_OAUTH_ISSUER`` then ``GHAT_OAUTH_ISSUER``;
    ``GHAT_IDENTITY_OAUTH_AUDIENCE`` then ``GHAT_OAUTH_AUDIENCE``;
    ``GHAT_IDENTITY_RESOURCE`` then ``GHAT_RESOURCE_URL``;
    ``GHAT_PUBLIC_URL`` then ``GHAT_PUBLIC_BASE_URL``.

    **A canonical name wins** whenever it holds a non-empty value; an empty
    canonical value counts as unset, so a deployment that exports the canonical
    name as a blank placeholder and the alias with a value still works.

    Two runtime modes follow from this object, not from separate flags:

    1. ``agentplane`` -- OAuth; the short-lived console JWT is the credential;
    2. ``local`` -- the standalone identity: a browser login with a signed
       session, and an opaque local token on REST and MCP
       (:class:`LocalIdentitySettings` owns that block).
    """

    #: The field segments. The name read is ``<BRAND>_GHAT_<field>``.
    SYSTEM_FIELD: ClassVar[str] = "IDENTITY_SYSTEM"
    ISSUER_FIELD: ClassVar[str] = "IDENTITY_OAUTH_ISSUER"
    AUDIENCE_FIELD: ClassVar[str] = "IDENTITY_OAUTH_AUDIENCE"
    JWKS_URI_FIELD: ClassVar[str] = "IDENTITY_OAUTH_JWKS_URI"
    RESOURCE_FIELD: ClassVar[str] = "IDENTITY_RESOURCE"
    PUBLIC_URL_FIELD: ClassVar[str] = "PUBLIC_URL"
    #: The canonical address of the REST/web surface, when this deployment
    #: publishes MCP and REST under different hostnames. The hint a tool prints
    #: for "where to add a repository" belongs to that surface, not to the MCP
    #: host that answered the call.
    REST_PUBLIC_URL_FIELD: ClassVar[str] = "REST_PUBLIC_URL"
    #: The browser session cookie this service reads (set by the user app).
    ACCESS_COOKIE_FIELD: ClassVar[str] = "ACCESS_COOKIE"
    #: Canonical names, composed from the brand when they are read.
    SYSTEM_ENV = ComposedName(SYSTEM_FIELD)
    ISSUER_ENV = ComposedName(ISSUER_FIELD)
    AUDIENCE_ENV = ComposedName(AUDIENCE_FIELD)
    JWKS_URI_ENV = ComposedName(JWKS_URI_FIELD)
    RESOURCE_ENV = ComposedName(RESOURCE_FIELD)
    PUBLIC_URL_ENV = ComposedName(PUBLIC_URL_FIELD)
    REST_PUBLIC_URL_ENV = ComposedName(REST_PUBLIC_URL_FIELD)
    ACCESS_COOKIE_ENV = ComposedName(ACCESS_COOKIE_FIELD)
    #: Names earlier releases spelled instead, read after the composed name and
    #: its pre-brand spelling (which :class:`Environment` supplies).
    ISSUER_ALIASES: ClassVar[tuple[str, ...]] = (f"{Brand.APP}_OAUTH_ISSUER",)
    AUDIENCE_ALIASES: ClassVar[tuple[str, ...]] = (f"{Brand.APP}_OAUTH_AUDIENCE",)
    RESOURCE_ALIASES: ClassVar[tuple[str, ...]] = (f"{Brand.APP}_RESOURCE_URL",)
    PUBLIC_URL_ALIASES: ClassVar[tuple[str, ...]] = (f"{Brand.APP}_PUBLIC_BASE_URL",)
    #: The audience id the central issuer binds to this application.
    DEFAULT_AUDIENCE: ClassVar[str] = "ghat"
    #: Keycloak's key publication path, below the realm issuer.
    JWKS_PATH: ClassVar[str] = "/protocol/openid-connect/certs"
    #: Where the MCP endpoint is mounted; the default resource appends it.
    MCP_PATH: ClassVar[str] = "/mcp"
    #: The cookie name every service of the organisation shares. Fixed, so a
    #: branded deployment still agrees with the user app and the console.
    DEFAULT_ACCESS_COOKIE = ComposedName("ACCESS", cookie=True)

    system: IdentitySystem = IdentitySystem.LOCAL
    issuer: str = ""
    audience: str = DEFAULT_AUDIENCE
    jwks_uri: str = ""
    resource: str = ""
    public_url: str = ""
    #: The REST/web origin, when it is not the same host as this surface.
    rest_public_url: str = ""
    #: The session cookie this service's pages read; set by the user app.
    access_cookie: str = ""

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
            self, "rest_public_url", self.rest_public_url.strip().rstrip("/")
        )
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
    def uses_local_identity(self) -> bool:
        """Whether this deployment signs people in through its own identity."""
        return self.system is IdentitySystem.LOCAL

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
        """Read the block: composed name first, then its aliases."""
        env = Environment.from_env(environ)
        issuer = env.first(cls.ISSUER_FIELD, *cls.ISSUER_ALIASES)
        declared = env.first(cls.SYSTEM_FIELD)
        system = IdentitySystem.parse(declared) if declared else cls.infer_system(issuer)
        return cls(
            system=system,
            issuer=issuer,
            audience=env.first(cls.AUDIENCE_FIELD, *cls.AUDIENCE_ALIASES),
            jwks_uri=env.first(cls.JWKS_URI_FIELD),
            resource=env.first(cls.RESOURCE_FIELD, *cls.RESOURCE_ALIASES),
            public_url=env.first(cls.PUBLIC_URL_FIELD, *cls.PUBLIC_URL_ALIASES),
            rest_public_url=env.first(cls.REST_PUBLIC_URL_FIELD),
            access_cookie=env.first(cls.ACCESS_COOKIE_FIELD),
        )

    @classmethod
    def infer_system(cls, issuer: str) -> IdentitySystem:
        """The system an unset selector implies: an issuer means ``agentplane``."""
        return IdentitySystem.AGENTPLANE if issuer else IdentitySystem.LOCAL


@dataclass(frozen=True)
class LocalIdentitySettings:
    """The standalone (``local``) deployment's own sign-in surface.

    A deployment with no authorization server still needs people: a login form
    on this process's own origin, a signed session cookie the browser carries,
    and a session secret only this process knows. That whole block is *this
    block*, and ``LOCAL`` mode cannot serve a request without it -- assembly
    refuses a local deployment that named no secret
    (:meth:`authorization.local.LocalIdentity.from_settings`), rather than
    falling back to an open endpoint.

    The names every attribute overrides are composed from the brand like every
    other setting (``<BRAND>_GHAT_LOCAL_SESSION_SECRET``), while the cookie
    *names* are fixed values: a cookie name is what the browser and this
    process agree on, not a private spelling, so a branded deployment still
    gets the same names unless it deliberately overrides them.

    ``session_secure`` defaults to true: a session cookie is a credential, and
    the only deployment that should turn it off is a plain-HTTP host on a
    loopback address. ``samesite`` is ``lax`` rather than ``strict`` because the
    login form itself is the one cross-document navigation a session must
    survive.
    """

    #: The field segments; each name read is ``<BRAND>_GHAT_<field>``.
    SESSION_SECRET_FIELD: ClassVar[str] = "LOCAL_SESSION_SECRET"
    SESSION_COOKIE_FIELD: ClassVar[str] = "LOCAL_SESSION_COOKIE"
    SESSION_SECURE_FIELD: ClassVar[str] = "LOCAL_SESSION_SECURE"
    SESSION_MAX_AGE_FIELD: ClassVar[str] = "LOCAL_SESSION_MAX_AGE"
    CSRF_COOKIE_FIELD: ClassVar[str] = "LOCAL_CSRF_COOKIE"
    #: Composed names, read through the same one resolver every field uses.
    SESSION_SECRET_ENV = ComposedName(SESSION_SECRET_FIELD)
    SESSION_COOKIE_ENV = ComposedName(SESSION_COOKIE_FIELD)
    SESSION_SECURE_ENV = ComposedName(SESSION_SECURE_FIELD)
    SESSION_MAX_AGE_ENV = ComposedName(SESSION_MAX_AGE_FIELD)
    CSRF_COOKIE_ENV = ComposedName(CSRF_COOKIE_FIELD)
    #: The defaults a host without an override gets. They are values, so they do
    #: not compose into an environment name.
    DEFAULT_SESSION_COOKIE: ClassVar[str] = "GHAT_SESSION"
    DEFAULT_CSRF_COOKIE: ClassVar[str] = "GHAT_CSRF"
    #: The form field the double-submit token is echoed in. Not a deployment
    #: value: the library's login template and the CSRF cookie are written
    #: together, so both halves stay here.
    CSRF_FORM_FIELD: ClassVar[str] = "csrf_token"
    #: Cookie path: this service serves its pages at the root of its own origin.
    COOKIE_PATH: ClassVar[str] = "/"
    #: ``SameSite`` for the session cookie (see the class docstring).
    SESSION_SAME_SITE: ClassVar[str] = "lax"

    #: The HMAC secret of the signed session cookie. Empty in ``local`` mode is
    #: a configuration error at assembly; there is no fallback credential.
    session_secret: str = ""
    session_cookie: str = DEFAULT_SESSION_COOKIE
    session_secure: bool = True
    #: Lifetime of one signed session, in seconds. Eight hours is one working
    #: day; the account row is re-read on every use, so a shorter value is not
    #: what makes revocation work -- the epoch is.
    session_max_age_seconds: int = 8 * 3600
    csrf_cookie: str = DEFAULT_CSRF_COOKIE

    @property
    def configured(self) -> bool:
        """Whether this deployment runs the standalone identity at all."""
        return bool(self.session_secret)

    @classmethod
    def from_env(cls) -> LocalIdentitySettings:
        """Read the ``LOCAL_*`` fields."""
        env = Environment.from_env()
        return cls(
            session_secret=env.first(cls.SESSION_SECRET_FIELD),
            session_cookie=env.text(cls.SESSION_COOKIE_FIELD, cls.DEFAULT_SESSION_COOKIE),
            session_secure=env.flag(cls.SESSION_SECURE_FIELD, True),
            session_max_age_seconds=env.integer(cls.SESSION_MAX_AGE_FIELD, 8 * 3600),
            csrf_cookie=env.text(cls.CSRF_COOKIE_FIELD, cls.DEFAULT_CSRF_COOKIE),
        )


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
        """Build settings from the ``DB_*`` fields."""
        env = Environment.from_env()
        return cls(
            host=env.text("DB_HOST", "localhost"),
            port=env.integer("DB_PORT", 5432),
            username=env.text("DB_USER", "root"),
            password=env.text("DB_PASSWORD", "password"),
            database=env.text("DB_NAME", "test_db"),
            sslmode=env.text("DB_SSLMODE", "prefer"),
            schema_name=env.text("DB_SCHEMA", "ghat"),
        )


@dataclass(frozen=True)
class PoolSettings:
    """Connection pool sizing."""

    min_size: int = 1
    max_size: int = 10

    @classmethod
    def from_env(cls) -> PoolSettings:
        """Build settings from the ``POOL_*`` fields."""
        env = Environment.from_env()
        return cls(
            min_size=env.integer("POOL_MIN", 1),
            max_size=env.integer("POOL_MAX", 10),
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
        """Build settings from the ``LOG_*`` fields."""
        env = Environment.from_env()
        return cls(
            capture_window_minutes=env.integer("LOG_CAPTURE_WINDOW_MINUTES", 60),
            capture_enabled=env.flag("LOG_CAPTURE", True),
            capture_retry_attempts=env.integer("LOG_CAPTURE_RETRIES", 6),
            capture_retry_delay_seconds=env.number("LOG_CAPTURE_RETRY_DELAY_SECONDS", 60.0),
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
        """Build settings from the ``CAPTURE_*`` and ``INSTANCE_ID`` fields."""
        env = Environment.from_env()
        return cls(
            worker_enabled=env.flag("CAPTURE_WORKER_ENABLED", False),
            workers=max(1, env.integer("CAPTURE_WORKERS", 1)),
            freshness_seconds=max(0, env.integer("CAPTURE_FRESHNESS_SECONDS", 900)),
            max_attempts=max(1, env.integer("CAPTURE_MAX_ATTEMPTS", 3)),
            timeout_seconds=max(1.0, env.number("CAPTURE_TIMEOUT_SECONDS", 120.0)),
            heartbeat_seconds=max(0.1, env.number("CAPTURE_HEARTBEAT_SECONDS", 15.0)),
            instance_id=env.text("INSTANCE_ID", ""),
            retries=max(1, env.integer("CAPTURE_WEBHOOK_RETRIES", 3)),
            retry_delay_seconds=max(0.0, env.number("CAPTURE_WEBHOOK_RETRY_DELAY_SECONDS", 5.0)),
            retention_days=max(0, env.integer("CAPTURE_RETENTION_DAYS", 7)),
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
        """Build settings from the ``AUTH_*`` and ``WEBHOOK_*`` fields."""
        env = Environment.from_env()
        return cls(
            cache_ttl_seconds=env.number("AUTH_CACHE_TTL_SECONDS", 30.0),
            cache_max_entries=env.integer("AUTH_CACHE_MAX_ENTRIES", 50_000),
            cache_refresh_backoff_seconds=env.number("AUTH_CACHE_REFRESH_BACKOFF_SECONDS", 5.0),
            webhook_max_body_bytes=env.integer("WEBHOOK_MAX_BODY_BYTES", 25 * 1024 * 1024),
            webhook_read_timeout_seconds=env.number("WEBHOOK_READ_TIMEOUT_SECONDS", 10.0),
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

    #: ``DELEGATED_STEP_UP_MAX_AGE``: how old the token's ``auth_time`` may be,
    #: in seconds, for a decision that changes something.
    max_age_seconds: int = 300
    #: ``DELEGATED_STEP_UP_ACR``: the ``acr`` the token must carry, e.g. an MFA
    #: context. Empty accepts any authentication context.
    required_acr: str = ""
    #: ``STEP_UP_URL``: where a session that must re-authenticate is sent. Empty
    #: derives it from the login URL (``/auth/continue`` -> ``/auth/step-up``),
    #: which is the user app's own layout.
    url: str = ""

    @classmethod
    def from_env(cls) -> StepUpSettings:
        """Build settings from the ``DELEGATED_STEP_UP_*`` and ``STEP_UP_URL`` fields."""
        env = Environment.from_env()
        return cls(
            max_age_seconds=env.integer("DELEGATED_STEP_UP_MAX_AGE", 300),
            required_acr=env.text("DELEGATED_STEP_UP_ACR", ""),
            url=env.text("STEP_UP_URL", ""),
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
    #: Extra ``Host`` values the MCP transport accepts, comma-separated, as an
    #: explicit override of the derivation from the published resource. These
    #: are not aliases of anything: the transport allowlist is a list, and a
    #: deployment behind a reverse proxy or with several entry points needs it.
    mcp_allowed_hosts: tuple[str, ...] = ()
    #: Extra ``Origin`` values, same shape and same reasoning.
    mcp_allowed_origins: tuple[str, ...] = ()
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
    #: Where the task pages are reachable, so the MCP process can build a URL.
    #: Empty means the task tools are not offered: a URL nobody can open is
    #: worse than no URL at all.
    task_web_url: str = ""
    #: How long a HITL task stays actionable, in seconds. A pending task past
    #: this deadline reads as ``expired``; no sweeper is involved.
    task_ttl_seconds: int = 900
    #: Base URL the shared webui stylesheets are linked from (a CDN or reverse
    #: proxy in front of ``/static/webui``). Empty means this application serves
    #: them itself, which is the offline-first default.
    web_asset_base_url: str = ""
    #: Shared secret for user-app to push local enable/disable changes.
    directory_sync_token: str = ""
    webhook_url: str = ""
    #: How long a silent channel stays "fresh" before an on-demand trigger
    #: probes it with a ping. Six hours by default; no background timer.
    webhook_stale_seconds: int = 21600
    #: The ambient GitHub token the two ``python -m`` debug entry points fall
    #: back on when no ``--token`` is given. No request path reads it: it exists
    #: so a debugging command does not have to reach for the environment itself.
    #: The composed name comes first; ``GITHUB_FINE_GRAINED_TOKEN``, the spelling
    #: an operator's shell already exports, is the last alias.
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
    #: ``BOOTSTRAP_PAT_NAME`` so the first-boot script and the runtime
    #: cannot name different rows.
    pat_name: str = "default"

    #: The ambient debug token's spelling from before the brand rule. Read after
    #: the composed name and its pre-brand alias, and dropped in the next release.
    DEBUG_TOKEN_ALIASES: ClassVar[tuple[str, ...]] = ("GITHUB_FINE_GRAINED_TOKEN",)

    @classmethod
    def from_env(cls) -> ServiceSettings:
        """Build settings from the service's fields."""
        env = Environment.from_env()
        events = env.items("DEFAULT_EVENTS")
        return cls(
            rest_host=env.text("REST_HOST", "0.0.0.0"),
            rest_port=env.integer("REST_PORT", 8000),
            mcp_host=env.text("MCP_HOST", "0.0.0.0"),
            mcp_port=env.integer("MCP_PORT", 8001),
            mcp_backchannel=env.flag("MCP_BACKCHANNEL", False),
            mcp_session_idle_timeout=env.number("MCP_SESSION_IDLE_TIMEOUT", 1800.0),
            mcp_allowed_hosts=env.items("MCP_ALLOWED_HOSTS"),
            mcp_allowed_origins=env.items("MCP_ALLOWED_ORIGINS"),
            webhook_host=env.text("WEBHOOK_HOST", "0.0.0.0"),
            webhook_port=env.integer("WEBHOOK_PORT", 18080),
            web_host=env.text("WEB_HOST", "0.0.0.0"),
            web_port=env.integer("WEB_PORT", 8002),
            delegated_web_url=env.text("DELEGATED_WEB_URL", ""),
            login_url=env.text("LOGIN_URL", ""),
            web_asset_base_url=env.text("WEB_ASSET_BASE_URL", ""),
            directory_sync_token=env.text("DIRECTORY_SYNC_TOKEN", ""),
            webhook_url=env.text("WEBHOOK_URL", ""),
            webhook_stale_seconds=env.integer("WEBHOOK_STALE_SECONDS", 6 * 3600),
            debug_github_token=env.first("DEBUG_GITHUB_TOKEN", *cls.DEBUG_TOKEN_ALIASES),
            webhook_ssl_certfile=env.text("WEBHOOK_SSL_CERTFILE", ""),
            webhook_ssl_keyfile=env.text("WEBHOOK_SSL_KEYFILE", ""),
            rest_ssl_certfile=env.text("REST_SSL_CERTFILE", ""),
            rest_ssl_keyfile=env.text("REST_SSL_KEYFILE", ""),
            mcp_ssl_certfile=env.text("MCP_SSL_CERTFILE", ""),
            mcp_ssl_keyfile=env.text("MCP_SSL_KEYFILE", ""),
            web_ssl_certfile=env.text("WEB_SSL_CERTFILE", ""),
            web_ssl_keyfile=env.text("WEB_SSL_KEYFILE", ""),
            webhook_ssl_hostname=env.text("WEBHOOK_SSL_HOSTNAME", ""),
            webhook_ssl_cafile=env.text("WEBHOOK_SSL_CAFILE", ""),
            webhook_ssl_crlfile=env.text("WEBHOOK_SSL_CRLFILE", ""),
            webhook_ssl_expiry_warn_days=env.integer("WEBHOOK_SSL_EXPIRY_WARN_DAYS", 30),
            webhook_ssl_check_ocsp=env.flag("WEBHOOK_SSL_CHECK_OCSP", False),
            default_events=(list(events) if events else ["workflow_run", "workflow_job"]),
            log_level=env.text("LOG_LEVEL", "INFO"),
            wait_max_seconds=env.number("WAIT_MAX_SECONDS", 300.0),
            pat_name=env.text("PAT_NAME", "default"),
            task_ttl_seconds=env.integer("TASK_TTL_SECONDS", 900),
            task_web_url=env.text("TASK_WEB_URL", ""),
        )


@dataclass(frozen=True)
class Settings:
    """All service settings, assembled once per process."""

    identity: IdentitySettings = field(default_factory=IdentitySettings.from_env)
    #: The standalone sign-in surface: empty secret means the operator-key shape.
    local_identity: LocalIdentitySettings = field(default_factory=LocalIdentitySettings.from_env)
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
