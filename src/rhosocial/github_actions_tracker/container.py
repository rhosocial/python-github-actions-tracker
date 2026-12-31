# src/rhosocial/github_actions_tracker/container.py
"""The composition root: what a process builds once, and how it is handed over.

An application is an assembler: it reads settings, opens the database, builds the
controllers, and hands the finished object to whatever serves requests. This
module is that object. A protocol adapter receives a :class:`Container`; it never
builds one, and it never reaches for a process-wide one.

Two entry points, and the difference is deliberate:

* :meth:`Container.build` assembles controllers and nothing else. It is what a
  test, a script and the operator CLI want: no ambient credential, so each
  repository's binding decides which token answers.
* :meth:`Container.start` is :meth:`build` plus the one asynchronous step, reading
  the deployment's fine-grained PAT out of the database. A server calls it inside
  an open connection scope, because that read is a query like any other.

The PAT is resolved once per process on purpose. Rotating it is a database
operation, so a rotation takes effect on restart -- the right trade for a token
that changes rarely, and the reason this object is built at startup rather than
per request.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from .authorization import AuthorizationService, IdentityVerifier, LocalIdentity
from .authorization.loader import WebhookSecretLoader
from .certificates import CertificateInspector, hostname_of
from .config import Settings, get_settings
from .controllers import (
    CaptureQueueData,
    CaptureWorker,
    DeliveryLedger,
    DispatchController,
    LogCaptureExecutor,
    QueryController,
    RepositoryController,
    RepositoryData,
    RunController,
    RunData,
    RunLogCapture,
    StatusController,
    TokenController,
    TriggerController,
    UserDirectoryController,
    WebhookController,
    WorkflowController,
)
from .core.interfaces import IGithubClient
from .core.run_tracker import RunTracker
from .credentials import get_provider
from .credentials.pat import pat_provider
from .credentials.resolver import resolve_for_repository
from .database import Database, no_connection
from .identity import build_identity_provider
from .introspection import CapacityAdvisor
from .services.github import (
    GithubCredentials,
    GithubRepositories,
    GithubRuns,
    GithubWebhooks,
)

logger = logging.getLogger(__name__)

#: The provider kind whose credential may accompany a process. The ambient slot
#: is a PAT concept -- an App mints a token per installation instead -- so it
#: names the PAT provider rather than the registry default. A second provider
#: gets its own ambient slot rather than a branch here.
AMBIENT_KIND = pat_provider.kind


@dataclass
class Container:
    """The controllers of one process, safe to share across requests.

    The controllers hold no per-request state: the connection is bound by the
    request, not by the controller, and the only mutable member is the
    :class:`RunTracker`, shared between the trigger and webhook controllers on
    purpose -- a run this process started is the one a delivery is expected for.

    ``credential`` is the ambient PAT every GitHub capability was built with, or
    ``None`` when the process routes per repository. It is kept for diagnostics
    only; the credential redacts itself and the token is never printed.

    ``schema_state`` is filled once, by :meth:`start`, from the database it is
    handed. It is a fact about the deployment at startup -- not something to
    re-ask on every readiness probe -- and it is reported without failing the
    probe: a missing table is something to alert on, not something that a load
    balancer can fix by taking the instance out of rotation.

    ``authorization`` is the in-memory credential snapshot the adapters ask
    *before* they touch the controllers: a request that cannot be authenticated
    must not cost a database connection. It belongs to the composition root
    rather than to a controller because it is read on the way in, and because
    every adapter needs the same answer to the same question.

    ``identity_verifier`` is the one JWKS-backed verifier of a console
    deployment, or ``None`` in ``local`` mode. It lives here for the same reason
    ``authorization`` does: the REST and MCP surfaces both accept the same
    console JWT, and one object means one key cache, one issuer and one audience
    for both -- a key the issuer rotates is picked up once, not per surface.
    """

    settings: Settings
    trigger: TriggerController
    query: QueryController
    status: StatusController
    token: TokenController
    repository: RepositoryController
    webhook: WebhookController
    workflow: WorkflowController
    database: Database | None = None
    credential: Any | None = None
    tracker: RunTracker | None = None
    authorization: AuthorizationService | None = None
    #: The shared console-token verifier, built from :attr:`settings`'
    #: identity block. ``None`` when the deployment selected ``local`` mode.
    identity_verifier: Any | None = None
    #: The standalone identity of a ``local`` deployment: the login surface's
    #: account source, the signed session and the one opaque-token verifier
    #: REST and MCP share. ``None`` in ``agentplane`` mode. In ``local`` mode it
    #: is present whenever a session secret is configured; a local deployment
    #: without one refuses to serve at the surfaces (and ``serve`` refuses to
    #: start), because there is no other credential.
    local_identity: Any | None = None
    #: The local user directory: the stable ``(issuer, subject)`` key behind a
    #: verified identity. Optional so a container built by a test or a script
    #: can omit it; the agentplane slice then resolves no user.
    directory: UserDirectoryController | None = None
    #: The one identity provider this deployment runs: browser session,
    #: credential verifier, user directory and evidence, behind one interface.
    #: ``identity_verifier`` and ``local_identity`` remain the objects the
    #: provider wraps, so existing wiring keeps one verifier per process.
    identity_provider: Any | None = None
    #: ``"ok"``, ``"missing: a, b"``, or ``None`` when nothing has asked yet.
    schema_state: str | None = None
    #: The capacity reader. Kept beside the controllers rather than inside them:
    #: asking the engine how full it is crosses every controller's boundary, so
    #: it belongs to the composition root.
    capacity: CapacityAdvisor | None = None
    #: The capture queue consumer, started and stopped by an application's
    #: lifespan. ``None`` when the process has no database or the deployment
    #: turned the worker off -- the queue still accepts work in that case.
    capture_worker: CaptureWorker | None = None
    #: The queue itself, for the observability and management surfaces (MCP
    #: status, REST, Web). Present whenever the process has a database, even
    #: when no worker runs here: observing a queue does not require consuming it.
    capture_queue: CaptureQueueData | None = None

    # -- construction ----------------------------------------------------------

    @classmethod
    def build(
        cls,
        *,
        settings: Settings | None = None,
        database: Database | None = None,
        client: IGithubClient | None = None,
        credential: Any | None = None,
        tracker: RunTracker | None = None,
        identity_verifier: Any | None = None,
        local_identity: Any | None = None,
    ) -> Container:
        """Assemble the controllers, without reading any credential.

        Args:
            settings: The process settings. Defaults to the environment's.
            database: The database seam, when the process has one. The webhook
                controller needs it for the one thing it does after answering:
                the eager log fetch of a failed job, which must take a
                connection of its own.
            client: GitHub client override -- a recording fake in a test.
            credential: The ambient credential, or ``None`` to route per
                repository.
            tracker: Run tracker override. Defaults to a fresh one, which the
                trigger and webhook controllers then share.
            identity_verifier: Console-token verifier override. A test supplies
                one so no token ever reaches a JWKS endpoint; ``None`` builds
                it from the settings' identity block (and ``local`` mode builds
                none at all).
            local_identity: Standalone-identity override. A test supplies one
                so no database is needed; ``None`` builds it from the settings
                in ``local`` mode, which refuses a deployment with no session
                secret.

        Returns:
            The controllers, ready to be handed to an adapter.
        """
        resolve = None if credential is not None else cls._binding_resolver(database)
        # One object per capability, handed to every controller that needs it:
        # the grouping is by GitHub resource, not by caller.
        github_runs = GithubRuns(client, credential=credential, resolve=resolve)
        github_repositories = GithubRepositories(client, credential=credential, resolve=resolve)
        github_webhooks = GithubWebhooks(client, credential=credential, resolve=resolve)
        runs_data = RunData(database=database)
        repositories_data = RepositoryData(runs_data=runs_data, database=database)
        ledger = DeliveryLedger(database=database)
        shared_tracker = tracker or RunTracker()

        resolved_settings = settings or get_settings()
        logs = RunLogCapture(
            readers=github_runs,
            runs_data=runs_data,
            settings=resolved_settings.logs,
        )
        capture_queue = CaptureQueueData(database=database, settings=resolved_settings.capture)
        # The consumer needs a database to lease rows from; the producer (the
        # webhook) enqueues even without one running in this process. Built only
        # when the deployment asks for it, so a test or CLI process that opens a
        # container does not start a background loop.
        capture_worker: CaptureWorker | None = None
        if database is not None and resolved_settings.capture.worker_enabled:
            capture_worker = CaptureWorker(
                queue=capture_queue,
                executor=LogCaptureExecutor(
                    queue=capture_queue,
                    runs_data=runs_data,
                    logs=logs,
                    readers=github_runs,
                    credential_for=cls._capture_credential(credential),
                    retries=resolved_settings.capture.retries,
                    retry_delay_seconds=resolved_settings.capture.retry_delay_seconds,
                ),
                settings=resolved_settings.capture,
            )
        # The capacity question needs the engine, not the controllers: it asks
        # the introspector directly and reports "not answerable" when the engine
        # has no such questions. Built unconditionally -- a deployment without a
        # database simply reports unavailable.
        capacity = CapacityAdvisor(database, runs_data)

        runs = RunController(runs=github_runs, runs_data=runs_data)
        dispatch = DispatchController(
            control=github_runs,
            readers=github_runs,
            runs_data=runs_data,
            tracker=shared_tracker,
        )
        query = QueryController(
            readers=github_runs,
            repositories=github_repositories,
            runs=runs,
            runs_data=runs_data,
            logs=logs,
        )
        trigger = TriggerController(dispatch=dispatch, runs=runs)
        # Built unconditionally, like the capacity advisor: a process without a
        # database still has to answer the static-bearer question, and the
        # snapshot half simply reports "nothing loaded" when there is nothing to
        # load it from.
        authorization = AuthorizationService.from_settings(resolved_settings)
        # The one console-token verifier, when the deployment selected
        # ``agentplane``. REST and MCP are handed this same object, so a key the
        # issuer rotates is fetched and cached once for the whole process.
        if identity_verifier is None:
            identity_verifier = IdentityVerifier.from_identity(resolved_settings.identity)
        # The standalone identity, which is what ``local`` mode runs on. Built
        # unconditionally in that mode -- a local deployment with no session
        # secret is refused at assembly rather than served unauthenticated. One
        # object for the same reason the console verifier is one: the web
        # pages, REST and MCP share one account source and one opaque-token
        # verifier, so a revocation is one fact everywhere.
        if resolved_settings.identity.uses_local_identity:
            if local_identity is None and resolved_settings.local_identity.configured:
                local_identity = LocalIdentity.from_settings(resolved_settings, database=database)
        else:
            # One identity system: the console deployment has no local store,
            # so an override is ignored rather than read.
            local_identity = None
        if database is not None:
            authorization.attach_loader(WebhookSecretLoader(database))
        directory = UserDirectoryController(database=database)
        identity_provider = build_identity_provider(
            resolved_settings,
            identity_verifier=identity_verifier,
            local_identity=local_identity,
            directory=directory,
        )
        repositories = RepositoryController(
            repositories=github_repositories,
            webhooks=github_webhooks,
            readers=github_runs,
            data=repositories_data,
            runs_data=runs_data,
            query=query,
            # The callback URL a repository hook must point at before this
            # service will manage it. Read once from the deployment's settings
            # and handed to both controllers that compare against it.
            webhook_url=resolved_settings.service.webhook_url,
            credential=credential,
            # Writing a secret is the one local event that makes a live snapshot
            # wrong, and it must not wait out a TTL: a delivery that arrives in
            # the same second as the rotation would otherwise be verified with
            # the key that was just replaced.
            on_secret_change=authorization.invalidate,
            database=database,
        )
        return cls(
            settings=resolved_settings,
            trigger=trigger,
            query=query,
            status=StatusController(
                repositories=repositories_data,
                runs=runs_data,
                deliveries=ledger,
            ),
            token=TokenController(
                probe=GithubCredentials(client, credential=credential), database=database
            ),
            repository=repositories,
            webhook=WebhookController(
                # The shared instance, not a second one: a fresh
                # ``GithubWebhooks(client, credential=...)`` here lost the
                # ``resolve`` half, so in a process without an ambient
                # credential (the CLI) every call this controller made went out
                # anonymous -- ``webhook ping`` answered 401 while
                # ``repo``-driven hook calls, which use the other instance,
                # worked.
                webhooks=github_webhooks,
                readers=github_runs,
                runs=runs,
                repositories=repositories_data,
                runs_data=runs_data,
                deliveries=ledger,
                webhook_url=resolved_settings.service.webhook_url,
                tracker=shared_tracker,
                database=database,
                captures=capture_queue,
            ),
            workflow=WorkflowController(repositories=repositories, trigger=trigger),
            capacity=capacity,
            capture_worker=capture_worker,
            capture_queue=capture_queue,
            database=database,
            credential=credential,
            tracker=shared_tracker,
            authorization=authorization,
            identity_verifier=identity_verifier,
            local_identity=local_identity,
            directory=directory,
            identity_provider=identity_provider,
        )

    @classmethod
    async def start(
        cls,
        database: Database | None = None,
        *,
        settings: Settings | None = None,
        client: IGithubClient | None = None,
        name: str | None = None,
    ) -> Container:
        """Build the controllers around the deployment's ambient PAT.

        Reading the PAT row and the schema state are queries; each borrows one
        connection for itself, so a caller does not have to hold one open for
        the whole build.
        """
        resolved = settings or get_settings()
        borrow = database.connection if database is not None else no_connection
        async with borrow():
            credential = await cls._ambient_credential(resolved, name)
        container = cls.build(
            settings=resolved,
            database=database,
            client=client,
            credential=credential,
        )
        async with borrow():
            container.schema_state = await container._schema_state()
        # The webhook secret snapshot, loaded once so the first delivery can be
        # verified from memory. A failure is recorded, not raised: the REST and
        # MCP surfaces authenticate their own credentials regardless, and
        # readiness is where "this instance cannot verify a delivery" is
        # reported.
        if container.authorization is not None:
            await container.authorization.start()
        _report_certificates(resolved)
        return container

    # -- probes ----------------------------------------------------------------

    async def readiness(self, surface: str = "rest") -> dict[str, Any]:
        """Report whether this process can serve a request right now.

        The one check that can change the answer is the database: every flow in
        this service reads or writes a row, so an instance that cannot reach its
        database answers nothing but errors. GitHub is deliberately absent -- a
        third party's outage must not drain every instance, and probing it would
        spend the rate limit the read paths rely on. Whether the ambient PAT
        resolved is absent too: routing per repository is a supported mode, and
        a credential problem is a per-call error, not a reason to stop routing.

        ``surface`` names the listener asking: the webhook receiver verifies
        every delivery from the in-memory snapshot, so "never loaded" means it
        cannot answer at all -- a 503 there. A snapshot that is merely stale
        still verifies, so it is reported and not failed. REST and MCP answer
        with the identity block's credential -- a local token in ``local``
        mode, the console JWT in ``agentplane`` mode -- and only report the
        snapshot's state.

        Args:
            surface: ``"webhook"``, ``"rest"``, ``"web"`` or ``"mcp"``.

        Returns:
            ``{"ready": bool, "checks": {...}}``. The checks are for a human or
            a log line; an orchestrator reads ``ready`` (or the HTTP status the
            adapter derives from it). Nothing here names a host, a user or a
            password.
        """
        checks: dict[str, Any] = {"container": "ok"}
        ready = True
        if self.database is None:
            ready = False
            checks["database"] = "not configured"
        else:
            try:
                await self.database.ping()
            except Exception as exc:  # noqa: BLE001 - a probe reports, never raises
                ready = False
                checks["database"] = f"{type(exc).__name__}: {exc}"
            else:
                checks["database"] = "ok"
        auth_ready, auth_check = self._authorization_check(surface)
        checks["auth_cache"] = auth_check
        if not auth_ready:
            ready = False
        if self.schema_state is not None:
            checks["schema"] = self.schema_state
        return {"ready": ready, "checks": checks}

    def _authorization_check(self, surface: str) -> tuple[bool, Any]:
        """The snapshot's contribution to readiness, as ``(ready, check)``.

        Only the webhook surface can be *unable* to answer: it is the one whose
        every request is verified from the snapshot, and a process that never
        loaded one cannot tell a real delivery from a forged one. A stale
        snapshot still answers correctly, so it is reported as stale rather than
        treated as failed -- draining every instance over a TTL that expired
        while the database was briefly unreachable would take the service down
        for something it is still able to do.
        """
        if self.authorization is None:
            return True, "not configured"
        report = self.authorization.status()
        if not report["enabled"]:
            # The cache is the rollback switch: verification falls back to a
            # short per-request lookup, which needs no preloaded snapshot.
            return True, "disabled"
        if surface == "webhook" and not report["loaded"]:
            return False, "not loaded (no webhook delivery can be verified)"
        return True, report

    async def healthy(self) -> bool:
        """``True`` when this process can serve; the MCP layer's health callback.

        The MCP surface answers with the identity block's credential, so its
        health is the REST shape of the question -- hence the default surface
        rather than ``"mcp"`` spelled out here.
        """
        report = await self.readiness()
        return bool(report["ready"])

    async def _schema_state(self) -> str:
        """Ask once, at startup, whether every table of the schema exists.

        A reachable database is not a database with tables: the ping proves the
        first answer, not the second. This is the one question cheap enough to
        ask once and wrong
        to ask on every probe (an ``information_schema`` read every ten seconds
        per instance). A missing table is reported in the readiness body and
        logged as an error, but it does not fail the probe: ``init`` owns
        creating the schema, and draining the instance would not create it.
        """
        if self.database is None:
            return "not checked (no database)"
        from .models.impl.postgres import missing_tables, schema_identifier

        # The schema the deploy placed its tables in, spelled the same way
        # provisioning spells it: `schema_identifier` answers `None` for
        # `public`, and `missing_tables` reads the backend's default then.
        schema = schema_identifier(self.settings.database.schema_name) or ""
        try:
            async with self.database.connection() as backend:
                missing = await missing_tables(backend, schema=schema)
        except Exception as exc:  # noqa: BLE001 - a degraded start is still a start
            logger.warning("Could not read the schema state: %s: %s", type(exc).__name__, exc)
            return f"unknown ({type(exc).__name__})"
        if missing:
            logger.error(
                "The database is missing %d table(s): %s. Run "
                "`rhosocial-github-actions-tracker-db init`.",
                len(missing),
                ", ".join(missing),
            )
            return f"missing: {', '.join(missing)}"
        return "ok"

    # -- helpers ---------------------------------------------------------------

    @staticmethod
    async def _ambient_credential(settings: Settings, name: str | None) -> Any | None:
        """Read the process's fine-grained PAT, or ``None`` when there is none.

        The rows are managed by ``docker/init.d`` (``credential pat ensure``) and
        by ``credential rotate``, both of which store what GitHub answered when
        the token was probed. Resolving the row here -- once, at startup -- is
        what preserves ``can_write`` / expiry semantics: the token is not trusted
        because it exists, it is trusted because it was verified.

        A missing or unusable PAT must not stop the service from starting:
        rotating it is a database operation, and doing that through the stopped
        service is impossible. Every failure therefore degrades to per-repository
        routing instead of raising.
        """
        alias = name or settings.service.pat_name
        provider = get_provider(AMBIENT_KIND)
        try:
            record = await provider.find_by_name(alias)
        except Exception as exc:  # noqa: BLE001 - a startup probe must not stop the service
            logger.warning(
                "Could not read the '%s' PAT (%s: %s); controllers resolve credentials "
                "per repository",
                alias,
                exc.__class__.__name__,
                exc,
            )
            return None
        if record is None:
            logger.info(
                "No '%s' PAT is registered; controllers resolve credentials per repository",
                alias,
            )
            return None
        if not record.is_active:
            logger.warning(
                "The '%s' PAT is deactivated; controllers resolve credentials per repository",
                alias,
            )
            return None
        try:
            credential = await provider.resolve(record.id or 0)
        except Exception as exc:  # noqa: BLE001 - an unusable PAT is a degraded start
            logger.warning(
                "The '%s' PAT cannot be used (%s); controllers resolve credentials per repository",
                alias,
                exc,
            )
            return None
        logger.info(
            "Controllers use the ambient '%s' PAT (identity=%s)", alias, credential.identity
        )
        return credential

    @staticmethod
    def _binding_resolver(database: Any):
        """``repo_full_name -> credential`` through ``ghat_repository_bindings``.

        A capability asks this before a GitHub call when the process has no
        ambient PAT. A repository that is not subscribed, or has no binding,
        answers ``None`` -- anonymous, which a public repository supports. A
        binding whose credential is dead raises: that must surface rather than
        degrade to an anonymous read that would report a 404 for a private
        repository.

        The three reads behind one answer borrow one connection and hold it for
        nothing else: no GitHub call happens inside this block.
        """
        data = RepositoryData(database=database)

        async def resolve(repo_full_name: str):
            if database is None:
                repo = await data.by_name(repo_full_name)
                if repo is None:
                    return None
                return await resolve_for_repository(repo)
            async with database.connection():
                repo = await data.by_name(repo_full_name)
                if repo is None:
                    return None
                return await resolve_for_repository(repo)

        return resolve

    @staticmethod
    def _capture_credential(ambient: Any):
        """``repo -> credential`` for the capture worker, at execution time.

        The worker has no user behind it, so this is the repository-level
        service credential: the binding when one exists, the process's ambient
        service PAT otherwise. Never a user token -- there is no user in scope
        to resolve one from.

        The reads behind one answer borrow the caller's connection scope (the
        worker opens one around this call): no GitHub call happens inside it.
        """

        async def resolve(repo: Any) -> Any | None:
            credential = await resolve_for_repository(repo)
            return credential if credential is not None else ambient

        return resolve

    # -- runtime ---------------------------------------------------------------

    @property
    def log_scope(self) -> Any:
        """How background work gets a connection of its own."""
        return self.database.connection if self.database is not None else None


def _report_certificates(settings: Settings) -> None:
    """Say what the webhook listener's certificate says, once per boot.

    Advisory by construction, and that is why the call is wrapped: the check
    exists to explain a failure before it happens, and a check that can itself
    stop a boot has inverted its purpose. Anything that goes wrong here -- an
    unreadable file, a ``cryptography`` that cannot parse what it is given -- is
    recorded and the process continues to the bind, where uvicorn will produce
    its own error.
    """
    try:
        service = settings.service
        inspector = CertificateInspector()
        report = inspector.inspect(
            certfile=service.webhook_ssl_certfile,
            keyfile=service.webhook_ssl_keyfile,
            hostname=hostname_of(settings),
            cafile=service.webhook_ssl_cafile or None,
            crlfile=service.webhook_ssl_crlfile or None,
            expiry_warn_days=service.webhook_ssl_expiry_warn_days,
            check_ocsp=service.webhook_ssl_check_ocsp,
        )
    except Exception as exc:  # noqa: BLE001 - the check must never stop a boot
        logger.warning("certificate check could not be completed: %s", exc)
        return

    if not report.available:
        # No certificate is configured at all: a plain-HTTP deployment, which
        # GitHub refuses to register a callback for -- but that is the
        # deployment's own choice and this module only reports certificates it
        # was given.
        if report.reason and "no certificate is configured" not in report.reason:
            logger.warning("certificate %s", report.reason)
        return

    for finding in report.findings:
        if finding.is_warning:
            logger.warning("certificate %s: %s", finding.code, finding.message)
        else:
            logger.info("certificate %s: %s", finding.code, finding.message)
    logger.info(
        "certificate check: %d warning(s), %d note(s)",
        len(report.warnings),
        len(report.notices),
    )


__all__ = ["AMBIENT_KIND", "Container"]
