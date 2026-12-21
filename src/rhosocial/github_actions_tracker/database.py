# src/rhosocial/github_actions_tracker/database.py
"""The database seam: one pool per process, one connection per coroutine.

``Model.configure()`` is per-class: configuring six models would open six
connections, and a transaction opened through one model would not cover a
statement issued through another. The answer is the library's own -- an
:class:`AsyncBackendPool` whose ``connection()`` publishes the acquired backend
on a ``ContextVar`` that ``Model.backend()`` reads before falling back to
``__backend__``.

So this is an object, and the scope is a method on it:

    async with database.connection():
        ...  # every model resolves to the same connection here

Nothing here is a free function: the pool is the library's, this class adds the
scope and a short audit trail to it, and the maintenance connection (does the
database exist, create it, drop it) is a second, separate object.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any, cast

from rhosocial.activerecord.backend.errors import ConnectionError as BackendConnectionError
from rhosocial.activerecord.backend.expression.objects.namespace import Database as DatabaseObject
from rhosocial.activerecord.backend.expression.statements.ddl_database import (
    CreateDatabaseStatement,
    DropDatabaseStatement,
)
from rhosocial.activerecord.backend.impl.postgres.backend import AsyncPostgresBackend
from rhosocial.activerecord.backend.impl.postgres.config import PostgresConnectionConfig
from rhosocial.activerecord.connection.pool import AsyncBackendPool, PoolConfig

from .config import Settings, get_settings
from .core.exceptions import DatabaseUnavailableError, ValidationError
from .credentials import PROVIDER_MODELS
from .models import (
    AsyncCaptureJob,
    AsyncDelegatedLinkRecord,
    AsyncGhatUser,
    AsyncGhatUserTombstone,
    AsyncJob,
    AsyncJobLog,
    AsyncRepository,
    AsyncRepositoryBinding,
    AsyncRepoWebhookSecret,
    AsyncStep,
    AsyncStepLog,
    AsyncUserRepository,
    AsyncWorkflow,
    AsyncWorkflowRun,
)


def _options_for_schema(schema: str) -> dict[str, str]:
    """The libpq `options` for one application schema.

    ``public`` only joins the path when a private schema is configured -- a
    database that still lives in ``public`` keeps the server's default.
    """
    options = {"timezone": "UTC"}
    schema = str(schema or "").strip()
    if schema and schema != "public":
        options["search_path"] = f"{schema},public"
    return options


def _startup_options(settings: Any) -> dict[str, str]:
    """The libpq `options` this application connects with.

    Pure function over settings, so the mapping is testable without a server.
    """
    return _options_for_schema(getattr(settings.database, "schema_name", ""))


class TrackerConnectionConfig(PostgresConnectionConfig):
    """A config whose libpq `options` survive the library's own `clone()`.

    `BaseConfig.to_dict()` flattens `options` into top-level keys, and `clone()`
    rebuilds via `type(config)(**to_dict())`. With a plain config, our
    `options={"timezone": "UTC"}` would come back as a `timezone=` constructor
    argument the postgres config does not accept — which is exactly what the
    `ghat orm` CLI hits when it applies a `--config sslrootcert=...` override.
    Keeping `options` nested in `to_dict()` makes the round trip lossless while
    leaving the backend's view (`config.options`) unchanged.
    """

    def to_dict(self) -> dict[str, Any]:
        data = super().to_dict()
        if self.options:
            for key in self.options:
                data.pop(key, None)
            data["options"] = dict(self.options)
        return data


#: Every model bound inside a :meth:`Database.connection` scope: the async twins
#: the service actually uses. The sync twins exist for parity and stay unbound.
#:
#: Provider models are prepended from ``PROVIDER_MODELS`` rather than listed
#: here, because the core must not name a provider's models. A binding row and
#: the credential it names have to resolve inside one connection scope, so they
#: share this tuple.
MODELS: tuple[type, ...] = (
    *PROVIDER_MODELS,
    AsyncGhatUser,
    AsyncGhatUserTombstone,
    AsyncRepository,
    AsyncRepositoryBinding,
    AsyncRepoWebhookSecret,
    AsyncUserRepository,
    AsyncWorkflow,
    AsyncWorkflowRun,
    AsyncJob,
    AsyncStep,
    AsyncStepLog,
    AsyncJobLog,
    AsyncCaptureJob,
    AsyncDelegatedLinkRecord,
)


@asynccontextmanager
async def no_connection() -> AsyncIterator[None]:
    """Stand-in for a row layer that has no database to borrow from.

    The tests bind the models to a backend directly, so their row layers run in
    the fixture's context and must not try to borrow anything. Assigning this to
    a row layer's ``_connection`` keeps that a single line at construction
    instead of a branch in every method.
    """
    yield


def connection_failure_message(settings: Settings, exc: BaseException) -> str:
    """Render a backend connect error as one actionable diagnosis."""
    db = settings.database
    return (
        f"Cannot connect to database {db.host}:{db.port}/{db.database}.\n"
        f"  Backend said: {exc}\n"
        "  This service will not start without its database. Check that the\n"
        f"  database '{db.database}' is running and reachable as "
        f"'{db.host}:{db.port}'\n"
        "  from this container, that the name resolves (Docker DNS needs\n"
        "  the container on the same network), and that the credentials\n"
        "  and TLS settings are correct."
    )


class Database:
    """The process's connection pool, and the coroutine scope over it.

    One instance per process. ``connection()`` is the only way a caller should
    reach the models: the pool's own context is what gives each task a
    connection of its own, and a model that resolves outside such a scope has no
    backend at all -- which is the correct answer, not an accident.
    """

    def __init__(
        self,
        pool: AsyncBackendPool,
        settings: Settings | None = None,
        *,
        identity_pool: AsyncBackendPool | None = None,
    ) -> None:
        self._pool = pool
        self._settings = settings
        #: A second pool, for the local identity application's tables. Only
        #: opened when the deployment selected ``GHAT_IDENTITY_MODE=local``:
        #: those tables belong to another application and are read-only here.
        self._identity_pool = identity_pool

    @classmethod
    async def create(cls, settings: Settings | None = None) -> Database:
        """Build the pool(s) this process will use."""
        resolved = settings or get_settings()
        pool = await AsyncBackendPool.create(
            PoolConfig(
                min_size=resolved.pool.min_size,
                max_size=resolved.pool.max_size,
                backend_factory=lambda: AsyncPostgresBackend(
                    connection_config=cls.connection_config(resolved)
                ),
            )
        )
        identity_pool = None
        if resolved.identity.is_local:
            identity_pool = await AsyncBackendPool.create(
                PoolConfig(
                    min_size=resolved.pool.min_size,
                    max_size=resolved.pool.max_size,
                    backend_factory=lambda: AsyncPostgresBackend(
                        connection_config=cls.identity_connection_config(resolved)
                    ),
                )
            )
        return cls(pool, resolved, identity_pool=identity_pool)

    @staticmethod
    def connection_config(settings: Settings) -> PostgresConnectionConfig:
        """The psycopg coordinates of one settings object."""
        db = settings.database
        return TrackerConnectionConfig(
            host=db.host,
            port=db.port,
            username=db.username,
            password=db.password,
            database=db.database,
            sslmode=db.sslmode,
            # Pin the session zone and the schema at connect time, as libpq
            # startup options. `timestamptz` values come back in the session's
            # zone, so leaving this to the server hands callers Asia/Shanghai on
            # an unconfigured database. libpq forwards `options` as
            # `-c key=value`, which applies once per physical connection instead
            # of a SET on every borrowed one -- the pool's reset never issues
            # SQL, so it persists.
            #
            # `search_path` is how one application keeps to its own schema:
            # unqualified names in a query, a DDL statement or a partition
            # plan resolve there, so neither the models nor the schema builder
            # has to name it. `public` stays second so extension objects
            # (``gin_trgm_ops``, ``gen_random_uuid``) remain reachable.
            options=_startup_options(settings),
        )

    @staticmethod
    def identity_connection_config(settings: Settings) -> PostgresConnectionConfig:
        """The psycopg coordinates of the local identity application's tables.

        ``GHAT_IDENTITY_CONNECTION`` names a connection outright (the deployment
        already registered it); otherwise the ``GHAT_IDENTITY_DB_*`` block is
        used, with every unset value falling back to the tracker's own database
        and the schema defaulting to ``public`` (see
        :meth:`IdentitySettings.database_for`).
        """
        if settings.identity.connection:
            from rhosocial.activerecord.backend.named_connection import (
                NamedConnectionResolver,
            )

            return cast(
                PostgresConnectionConfig,
                NamedConnectionResolver(settings.identity.connection).load().resolve({}),
            )
        identity = settings.identity.database_for(settings.database)
        return TrackerConnectionConfig(
            host=identity.host,
            port=identity.port,
            username=identity.username,
            password=identity.password,
            database=identity.database,
            sslmode=identity.sslmode,
            options=_options_for_schema(identity.schema_name),
        )

    @property
    def pool(self) -> AsyncBackendPool:
        """The underlying pool, for code that needs the library's own API."""
        return self._pool

    @property
    def identity_pool(self) -> AsyncBackendPool | None:
        """The identity application's pool, when local identity mode opened one."""
        return self._identity_pool

    def connection(self, *, timeout: float | None = None) -> Any:
        """Make one pooled connection the scope's connection for every model.

        The binding is the pool's own connection context (a ``ContextVar``), not
        an assignment to the model classes. That distinction is the whole point:
        ``__backend__`` is a **class attribute**, so writing it per request lets
        two concurrent requests overwrite each other's connection and restore a
        stale value afterwards -- one request then writes through another
        request's connection.

        Nested scopes reuse the outer connection rather than acquiring a second,
        because the pool's own context is already a ``ContextVar`` and a second
        acquire would deadlock against a pool at ``max_size``.

        ``timeout`` is how long to wait for a permit before giving up; the pool's
        own default applies when it is omitted.
        """
        return self._connection(timeout)

    @asynccontextmanager
    async def startup_connection(self, *, timeout: float | None = None) -> AsyncIterator[None]:
        """Borrow one connection for a cold start, with an actionable error.

        A listener cannot serve until it has built its container, and building
        the container reads the PAT row — a query. The backend's connect failure
        is a verbose traceback naming psycopg internals; at startup that is the
        one failure an operator is least likely to diagnose from a stack trace,
        because the cause is almost always outside the process: the database
        container not up yet, a wrong container name, or a missing DNS route.

        Wrap only the cold-start borrow (not every request). A request that
        fails mid-life keeps the backend's own error; turning a transient blip
        into a startup diagnosis there would be misleading.
        """
        try:
            async with self.connection(timeout=timeout):
                yield
        except BackendConnectionError as exc:
            source = self._settings or get_settings()
            raise DatabaseUnavailableError(connection_failure_message(source, exc)) from exc

    @asynccontextmanager
    async def _connection(
        self, timeout: float | None = None
    ) -> AsyncIterator[AsyncPostgresBackend]:
        async with self._pool.connection(timeout) as backend:
            # The session zone is pinned at connect time by `options` in
            # connection_config(), not here. Issuing a SET on every borrow would
            # add a round trip to every database operation for a fact that is
            # already true of the physical connection.
            yield backend

    @asynccontextmanager
    async def identity_connection(self) -> AsyncIterator[AsyncPostgresBackend]:
        """One connection to the identity application's tables, read-only.

        Its own pool, never the tracker's: the tables belong to another
        application, may live in another database, and must never share a
        transaction scope with this service's writes. The pool publishes the
        backend on the same ContextVar every model reads, so a model bound
        inside this block resolves here -- keep the block around the identity
        helper call only, and issue no tracker query inside it.
        """
        if self._identity_pool is None:
            raise RuntimeError(
                "the identity database is not configured; GHAT_IDENTITY_MODE=local opens it"
            )
        async with self._identity_pool.connection() as backend:
            yield backend

    async def ping(self, *, timeout: float = 2.0) -> None:
        """Prove the database answers one trivial query, or raise.

        This is the readiness check, so it is bounded and it is cheap: a probe
        that waits on the pool forever turns "the database is slow" into "the
        probe never returns", which reads as a dead process. The bound is also
        the honest answer to a saturated pool -- an instance that cannot get a
        connection within two seconds cannot serve a request either.

        The check is the backend's own ``ping`` and nothing else. Whether the
        *schema* exists is a startup question (``missing_tables``), not one to
        ask every ten seconds; a reachable database with no tables is reported
        separately.

        Raises:
            TimeoutError: No connection and answer within ``timeout`` seconds.
            Exception: Whatever the driver raises -- unreachable host, refused
                credentials, a closed pool.
        """

        async def check() -> None:
            async with self._pool.connection() as backend:
                await backend.ping()

        try:
            await asyncio.wait_for(check(), timeout)
        except asyncio.TimeoutError as exc:
            raise TimeoutError(f"no answer within {timeout:g}s") from exc

    async def close(self) -> None:
        """Close the pool(s) and every connection in them."""
        if not self._pool.is_closed:
            await self._pool.close()
        if self._identity_pool is not None and not self._identity_pool.is_closed:
            await self._identity_pool.close()


class PostgresServer:
    """The maintenance connection: does the database exist, create it, drop it.

    The service connects to one database; these questions are about the database
    itself, and PostgreSQL refuses ``CREATE``/``DROP DATABASE`` from a connection
    to the database in question -- so they go through a separate connection to a
    database that already exists.
    """

    #: The only database names this class interpolates into DDL. PostgreSQL has
    #: no bind parameters for CREATE DATABASE, so the name is validated first and
    #: the statement stays free of injection surfaces.
    NAME = re.compile(r"^[A-Za-z0-9_-]{1,63}$")

    def __init__(
        self,
        connection_config: PostgresConnectionConfig,
        maintenance_database: str = "postgres",
    ) -> None:
        self._config = connection_config
        self._maintenance_database = maintenance_database

    async def exists(self) -> bool:
        """Report whether the configured database exists, without creating it.

        The read goes through the maintenance connection: connecting to a
        database that does not exist fails at the driver, which cannot tell
        "absent" apart from "unreachable". ``is-initialized`` needs that
        distinction -- an absent database is a first boot, an unreachable one is
        an error.
        """
        name = self._checked_name()
        async with self._maintenance() as backend:
            return await self._exists_on(backend, name)

    async def ensure(self) -> bool:
        """Create the configured database when the server does not have it.

        A first deployment points at a database name that may not exist, and this
        project keeps no migrations: ``CREATE TABLE IF NOT EXISTS`` needs a
        database to run in. Creating it here makes a fresh deployment -- a
        container's first boot, a new environment -- converge with no manual
        step, while an existing database is left untouched.

        Returns:
            ``True`` when the database was created, ``False`` when it already
            existed.

        Raises:
            ValidationError: If the configured database name is not a safe
                identifier.
            GhatError: If the server is unreachable.
        """
        name = self._checked_name()
        async with self._maintenance() as backend:
            if await self._exists_on(backend, name):
                return False
            statement = CreateDatabaseStatement(
                backend.dialect, DatabaseObject(backend.dialect, name)
            )
            sql, params = statement.to_sql()
            await backend.execute(sql, params)
            return True

    async def drop(self) -> bool:
        """Drop the configured database, terminating its connections first.

        The counterpart to :meth:`ensure`, for a deployment that is being torn
        down. ``WITH (FORCE)`` is the engine's own way to detach the remaining
        sessions -- PostgreSQL refuses to drop a database while another
        session is attached.

        Returns:
            ``True`` when the database was dropped, ``False`` when it did not
            exist.

        Raises:
            ValidationError: If the configured database name is not a safe
                identifier, or names the maintenance database.
            GhatError: If the server is unreachable.
        """
        name = self._checked_name()
        if name == self._maintenance_database:
            raise ValidationError(
                f"Refusing to drop the maintenance database '{name}'; choose another "
                "GHAT_DB_NAME or --maintenance-db"
            )

        async with self._maintenance() as backend:
            if not await self._exists_on(backend, name):
                return False
            statement = DropDatabaseStatement(
                backend.dialect,
                Database(backend.dialect, name),
                if_exists=True,
                force=True,
            )
            sql, params = statement.to_sql()
            await backend.execute(sql, params)
            return True

    @asynccontextmanager
    async def _maintenance(self) -> AsyncIterator[AsyncPostgresBackend]:
        """A connection to a database that already exists."""
        backend = AsyncPostgresBackend(
            connection_config=replace(self._config, database=self._maintenance_database)
        )
        await backend.connect()
        try:
            # The introspector's answers are gated on the server version.
            await backend.introspect_and_adapt()
            yield backend
        finally:
            await backend.disconnect()

    async def _exists_on(self, backend: AsyncPostgresBackend, name: str) -> bool:
        """Whether the server lists ``name``, asked of the engine's introspector."""
        databases = await backend.introspector.status.list_databases()
        return any(item.name == name for item in databases)

    def _checked_name(self) -> str:
        """Validate the database name before it is interpolated into DDL."""
        name = self._config.database
        if not self.NAME.fullmatch(name):
            raise ValidationError(
                f"Database name '{name}' is not a valid identifier; use letters, "
                "digits, dash and underscore only"
            )
        return name


__all__ = ["MODELS", "Database", "PostgresServer", "TrackerConnectionConfig"]
