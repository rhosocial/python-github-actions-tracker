# src/rhosocial/github_actions_tracker/controllers/repository.py
"""The repository controller: subscription flows, and the rows behind them.

A controller is a group of flows. :class:`RepositoryController` decides *when*
to subscribe, refresh or unsubscribe, and settles which credential answers;
:class:`RepositoryData` below decides *how* that lands in the database.

Making a subscription is a fetch-then-store sequence, and the order is the
point: store the repository, record the binding, cache the workflow list, and
only then arm the webhook. A repository whose workflow list could not be read is
still a subscription -- the operator refreshes it once the credential is fixed.

The binding is the one row here that points at another project's table:
``(provider_kind, provider_ref)`` is an opaque pair, so the row layer stores it
without knowing that today it names a ``ghat_pat_credentials`` row."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from ..core.exceptions import (
    GhatError,
    GithubAPIError,
    RepositoryNotFoundError,
    RepositoryNotRegisteredError,
    TokenNotFoundError,
    ValidationError,
    map_api_error,
)
from ..credentials import default_provider_kind
from ..models import AsyncRepository, AsyncUserRepository, AsyncWorkflow
from ..models.binding import AsyncRepositoryBinding
from ..models.webhook_secret import (
    STATE_PENDING_USER,
    STATE_PUSHED,
    STATE_UNKNOWN,
    AsyncRepoWebhookSecret,
)
from ..services.github.payloads import GithubPayloads
from ..services.github.protocols import RepositoryReader, RunReader, WebhookManager
from ..views import BindingSummary, RunRecord, WebhookStatusView, _clean_str
from .mixins import DatabaseConnectionMixin
from .protocols import ConnectionSource, RecordReader
from .run import RunData

if TYPE_CHECKING:
    from ..models import AsyncWorkflowRun

__all__ = [
    "DEFAULT_WEBHOOK_EVENTS",
    "RepositoryController",
    "RepositoryData",
]


logger = logging.getLogger(__name__)

#: Events a webhook subscribes to by default.
DEFAULT_WEBHOOK_EVENTS: tuple[str, ...] = ("workflow_run", "workflow_job")

#: Provider kind this service binds repositories to when the caller names none.
#: It is the registry's default, so a second provider does not edit this module.
CREDENTIAL_KIND = default_provider_kind()


def _filtered(repos: Sequence[AsyncRepository], filter: str | None) -> list[AsyncRepository]:
    """Keep the repositories whose full name contains ``filter``."""
    if not filter:
        return list(repos)
    needle = filter.lower()
    return [repo for repo in repos if needle in repo.full_name.lower()]


class RepositoryController(DatabaseConnectionMixin):
    """Manage repository subscriptions and their cached workflows.

    Args:
        repositories: Repository metadata, workflows and pull requests.
        webhooks: The hooks this service owns.
        readers: Run reads, used by the pull-request lookup.
        runs: The read path that adopts or updates a run.
        data: The controller that owns repository rows.
        runs_data: The controller that owns run rows.
        query: Used to shape the runs a pull-request lookup returns.
        webhook_url: The callback URL this service publishes
            (``GHAT_WEBHOOK_URL``), handed in by the composition root. A hook
            whose ``config.url`` differs from it is somebody else's, and is
            left alone.
        credential: The ambient credential, when the process has one. It wins
            over a caller-supplied id, because in a single-PAT deployment every
            repository is bound to it.
        kind: Provider kind of the ambient credential.
    """

    def __init__(
        self,
        *,
        repositories: RepositoryReader,
        webhooks: WebhookManager,
        readers: RunReader,
        data: RepositoryData,
        runs_data: RunData,
        query: RecordReader,
        webhook_url: str,
        credential: Any | None = None,
        kind: str = CREDENTIAL_KIND,
        on_secret_change: Callable[[], None] | None = None,
        database: ConnectionSource | None = None,
    ) -> None:
        super().__init__(database=database)
        self._repositories = repositories
        self._webhooks = webhooks
        self._readers = readers
        self._store = data
        self._runs_data = runs_data
        self._query = query
        self._credential = credential
        self._kind = kind
        #: The callback URL this service publishes (``GHAT_WEBHOOK_URL``). It
        #: is passed in rather than read here: the value is a deployment
        #: coordinate, and this layer never touches the environment.
        self._webhook_url = webhook_url
        #: Told after a secret is written, so the process-wide authorization
        #: snapshot stops answering from the row it just replaced. A callback
        #: rather than an imported service: this layer decides *when* the fact
        #: changed, and the composition root decides what holds the snapshot.
        self._on_secret_change = on_secret_change

    def _secrets_changed(self) -> None:
        """Announce a local secret write. Never fails the flow that caused it."""
        if self._on_secret_change is None:
            return
        try:
            self._on_secret_change()
        except Exception as exc:  # noqa: BLE001 - a cache miss must not fail a write
            logger.debug("could not announce a secret change: %s", exc)

    # -- subscriptions ---------------------------------------------------------

    async def subscribe_repository(
        self,
        full_name: str,
        token_id: int | None = None,
        create_webhook: bool = False,
        webhook_url: str | None = None,
        webhook_secret: str | None = None,
    ) -> AsyncRepository:
        """Subscribe to a repository.

        Args:
            full_name: ``owner/repo``.
            token_id: Provider-owned credential id to bind; omit to use the
                active one (or the ambient credential, when the process has one).
            create_webhook: Create the GitHub webhook too, pushing the stored
                secret to GitHub. Requires the Administration **write**
                permission; when GitHub refuses, the secret is returned for the
                operator to paste instead.
            webhook_url: Callback URL; defaults to the deployment's
                ``GHAT_WEBHOOK_URL``.
            webhook_secret: The secret to register. When omitted a fresh one is
                generated -- the point of a per-repository secret is that nobody
                has to invent one.

        Returns:
            The stored repository. An existing subscription is returned
            unchanged, binding included -- subscribing twice is not an error.

        Raises:
            ValidationError: Malformed name, webhook creation on an anonymous
                subscription, or a credential with no provider pair to bind.
            RepositoryNotFoundError: GitHub does not expose the repository.
        """
        name = (full_name or "").strip()
        if not name or "/" not in name:
            raise ValidationError(f"Invalid repository full name '{full_name}'")

        credential = await self._credential_for(token_id)
        if create_webhook and credential is None:
            raise ValidationError(
                "Webhook creation requires a bound credential; anonymous "
                "subscriptions must configure their webhook on GitHub's web UI."
            )

        existing = await self._store.by_name(name)
        if existing is not None:
            return existing

        info = await self._repo_info(credential, name)
        repo = await self._store.store(info, name)

        if credential is not None:
            await self._bind(repo, credential, token_id)
            logger.info(
                "Subscribed to '%s' with credential '%s'",
                name,
                getattr(credential, "identity", "") or "unknown",
            )
        else:
            logger.info("Subscribed to '%s' anonymously", name)

        await self._register_secret(repo, webhook_secret, create_webhook, webhook_url)
        await self._refresh_workflows(repo, strict=False)
        return repo

    async def unsubscribe_repository(
        self,
        full_name: str | None = None,
        repo_id: int | None = None,
    ) -> None:
        """Unsubscribe from a repository and drop its cached data.

        Remote hooks pointing at this service are removed first, on a best-effort
        basis; the local teardown is the model's, because it must complete even
        when GitHub cannot be reached.

        Raises:
            ValidationError: Neither identifier was given.
            RepositoryNotFoundError: The repository is not tracked.
        """
        if full_name is None and repo_id is None:
            raise ValidationError("Either full_name or repo_id is required")

        repo = (
            await self._store.by_name(full_name)
            if repo_id is None
            else await self._store.by_id(repo_id)
        )
        if repo is None:
            raise RepositoryNotFoundError(f"Repository '{full_name or repo_id}' is not tracked")

        await self._delete_own_hooks(repo)
        # The secret goes with the subscription: leaving it behind would make a
        # later re-subscribe inherit a key nobody re-confirmed.
        async with self.connection():
            await AsyncRepoWebhookSecret.clear(repo.id or 0)
        self._secrets_changed()
        await self._store.remove(repo)

    async def bind_credential(self, full_name: str, kind: str, ref: int) -> None:
        """Point a subscribed repository at a credential, replacing any previous one.

        ``(kind, ref)`` is the provider's opaque pair -- the same one
        ``subscribe_repository`` records -- so binding afterwards lands in the
        same row as binding at subscription time. Runs and jobs are keyed by the
        repository, so changing the credential keeps the history.

        Raises:
            RepositoryNotFoundError: The repository is not tracked.
            ValidationError: No provider pair was given, so there is nothing a
                binding row could point at.
        """
        if not kind or ref is None:
            raise ValidationError(
                "A binding needs a provider kind and ref; pass a resolved credential "
                f"reference such as '{self._kind}/work'."
            )
        repo = await self.repository(full_name)
        await self._store.bind(repo.id or 0, kind, ref)

    async def unbind_credential(self, full_name: str) -> bool:
        """Return a repository to anonymous access.

        Returns:
            Whether the repository had a binding to drop. A repository that was
            already anonymous is not an error -- the caller wanted it unbound,
            and it is.

        Raises:
            RepositoryNotFoundError: The repository is not tracked.
        """
        repo = await self.repository(full_name)
        return await self._store.unbind(repo.id or 0)

    async def list_repositories(self, filter: str | None = None) -> list[AsyncRepository]:
        """List every subscribed repository, optionally filtered by name.

        The operator path: it sees all rows, including the unowned legacy
        ones. A caller acting for a user uses
        :meth:`list_repositories_for_user`.
        """
        return _filtered(await self._store.list_all(), filter)

    async def list_repositories_for_user(
        self, user_id: int, filter: str | None = None
    ) -> list[AsyncRepository]:
        """List the repositories one user registered, optionally filtered by name.

        Registration is per-user access over global repository rows: a
        repository nobody registered is still tracked, it just is not this
        user's to operate on.
        """
        return _filtered(await self._store.list_for_user(user_id), filter)

    async def discover_repositories(self, token_id: int | None = None) -> list[dict[str, Any]]:
        """List the repositories a credential can access on GitHub.

        Raises:
            TokenNotFoundError: No credential is registered to ask with.
        """
        credential = await self._credential_for(token_id)
        if credential is None:
            raise TokenNotFoundError("No credential configured")
        return list(await self._repositories.list_accessible_repos(credential))

    # -- workflows -------------------------------------------------------------

    async def list_workflows(self, repository: str) -> list[AsyncWorkflow]:
        """List the workflow definitions of a repository.

        The cache answers first; an empty cache is refreshed from GitHub once,
        because a caller asking for the workflows of a repository that was
        subscribed a moment ago must not be told there are none.
        """
        repo = await self.repository(repository)
        workflows = await self._store.workflows(repo)
        if not workflows:
            workflows = await self.refresh_workflows(repo_id=repo.id or 0)
        return workflows

    async def workflows_of(self, full_names: Sequence[str]) -> dict[str, list[AsyncWorkflow]]:
        """Each repository's workflows, keyed by ``owner/repo``.

        One query for the whole batch; a repository whose cache came back empty
        is asked of GitHub once -- the same rule :meth:`list_workflows` applies,
        because an empty cache means "not synced yet", not "has no workflows".
        A repository GitHub cannot answer for is reported with no workflows
        instead of failing the batch: this is a status report, and fourteen
        answers plus one gap beat no answer at all.

        Args:
            full_names: ``owner/repo`` names. An unknown name is skipped.
        """
        repos = []
        for name in full_names:
            repo = await self._store.by_name(name)
            if repo is not None:
                repos.append(repo)

        by_id = await self._store.workflows_of([repo.id or 0 for repo in repos])
        result: dict[str, list[AsyncWorkflow]] = {}
        for repo in repos:
            workflows = by_id.get(repo.id or 0, [])
            if not workflows:
                try:
                    workflows = await self.refresh_workflows(repo_id=repo.id or 0)
                except GhatError as exc:
                    logger.warning("Could not read the workflows of %s: %s", repo.full_name, exc)
                    workflows = []
            result[repo.full_name] = workflows
        return result

    async def binding_summary(self) -> BindingSummary:
        """How many subscriptions answer with a bound credential.

        A repository with no binding reads anonymously, which a public
        repository supports, so the anonymous half is a figure to report rather
        than a fault.
        """
        repos = await self._store.list_all()
        bound = await self._store.bound_ids()
        with_credential = sum(1 for repo in repos if repo.id in bound)
        return BindingSummary(bound=with_credential, anonymous=len(repos) - with_credential)

    async def get_workflow(self, repository: str, workflow: str) -> AsyncWorkflow:
        """Resolve one workflow of a repository by path, name or id.

        Raises:
            WorkflowNotFoundError: Nothing matches; the message lists what the
                repository does have.
        """
        repo = await self.repository(repository)
        await self.list_workflows(repository)
        return await self._store.workflow(repo, workflow)

    async def refresh_workflows(
        self,
        repository: str | None = None,
        repo_id: int | None = None,
    ) -> list[AsyncWorkflow]:
        """Refresh the cached workflow list of a repository from GitHub.

        Existing rows are updated in place and new ones are stored; workflows
        that disappeared upstream are kept, so historical runs stay resolvable.

        Raises:
            ValidationError: Neither identifier was given.
            RepositoryNotFoundError: The repository is not tracked.
        """
        if repo_id is None:
            if repository is None:
                raise ValidationError("Either repository or repo_id is required")
            repo = await self.repository(repository)
        else:
            repo = await self._store.by_id(repo_id)
            if repo is None:
                raise RepositoryNotFoundError(f"Repository {repo_id} not found")
        return await self._refresh_workflows(repo)

    async def get_repository_info(self, repository: str) -> dict[str, Any]:
        """Describe a subscribed repository, from the stored row."""
        return self._info(await self.repository(repository))

    async def repository_for_user(self, repository: str, user_id: int) -> AsyncRepository:
        """The tracked repository, if this user registered access to it.

        Raises:
            RepositoryNotFoundError: The repository is not tracked at all.
            RepositoryNotRegisteredError: It is tracked, but not registered
                for this user -- the caller's next step is a user task on
                their own access, not an operator subscription.
        """
        repo = await self._store.by_name(repository)
        if repo is None:
            raise RepositoryNotFoundError(f"Repository '{repository}' is not tracked")
        if not await self._store.is_registered(user_id, repo):
            raise RepositoryNotRegisteredError(
                f"Repository '{repo.full_name}' is not registered for this user; "
                'ask the user whether to register it (task_request "repo_register")'
            )
        return repo

    async def get_repository_info_for_user(self, repository: str, user_id: int) -> dict[str, Any]:
        """Describe a repository this user registered; see :meth:`repository_for_user`."""
        return self._info(await self.repository_for_user(repository, user_id))

    @staticmethod
    def _info(repo: AsyncRepository) -> dict[str, Any]:
        """The describe payload of one stored repository row."""
        return {
            "full_name": repo.full_name,
            "owner": repo.owner,
            "name": repo.name,
            "is_private": repo.is_private,
            "default_branch": repo.default_branch,
            "subscribed_at": repo.created_at,
        }

    # -- pull requests ---------------------------------------------------------

    async def pull_request_runs(
        self,
        repository: str,
        number: int,
        sync_jobs: bool = True,
    ) -> list[RunRecord]:
        """Find and store the CI runs of a pull request.

        GitHub has no PR-number filter on the runs endpoint, so the lookup is
        two steps: read the pull request for its ``head.sha``, fetch the runs of
        that commit, then keep the ones attributed to this pull request.

        An empty answer is a real answer (no runs, or none visible to the
        credential), not an error.

        Args:
            repository: ``owner/repo``.
            number: Pull request number.
            sync_jobs: Also store each run's jobs and steps.

        Raises:
            RepositoryNotFoundError: The repository is not tracked, or the pull
                request does not exist / is not visible.
        """
        repo = await self.repository(repository)

        try:
            pull = await self._repositories.get_pull_request(repository, number)
        except GhatError as exc:
            mapped = map_api_error(exc)
            if isinstance(mapped, GithubAPIError) and mapped.status_code == 404:
                raise RepositoryNotFoundError(
                    f"Pull request #{number} of '{repository}' was not found"
                ) from exc
            raise mapped from exc

        head = pull.get("head") or {}
        head_sha = str(head.get("sha") or "").strip() if isinstance(head, Mapping) else ""
        if not head_sha:
            return []

        try:
            remote_runs = await self._readers.list_runs(repository, head_sha=head_sha, per_page=100)
        except GhatError as exc:
            mapped = map_api_error(exc)
            if isinstance(mapped, GithubAPIError) and mapped.status_code == 404:
                return []
            raise mapped from exc

        stored: list[AsyncWorkflowRun] = []
        for remote in remote_runs:
            if not self._runs_data.belongs_to_pull_request(remote, number, head_sha):
                continue
            github_run_id = int(remote.get("id") or 0)
            if not github_run_id:
                continue

            run = await self._runs_data.run(github_run_id)
            if run is None:
                run = await self._runs_data.adopt_run(repo, remote)
            else:
                if not await self._runs_data.belongs_to(run, repo):
                    continue
                run = await self._runs_data.update_run(run, remote)

            # The pull request is already in hand, so its base branch costs
            # nothing -- and it is often the only place to get it: the run
            # payload stops carrying ``pull_requests`` once the PR is closed.
            pull_base = pull.get("base") if isinstance(pull, Mapping) else None
            pull_base_ref = (
                str(pull_base.get("ref") or "").strip() if isinstance(pull_base, Mapping) else ""
            )
            if pull_base_ref and not run.base_ref:
                run.base_ref = pull_base_ref
                # The run came from a store read whose scope has already closed;
                # borrow one for the write so the model has a backend.
                async with self.connection():
                    await run.save()

            if sync_jobs:
                jobs = await self._readers.get_run_jobs(repository, github_run_id)
                await self._runs_data.sync_jobs(run, jobs)
            stored.append(run)

        return await self._query.records(stored, repository)

    # -- internals -------------------------------------------------------------

    async def repository(self, full_name: str) -> AsyncRepository:
        """The tracked repository, or ``RepositoryNotFoundError``.

        The existence check every write path repeats: binding a credential,
        reading a workflow list, or acting on a repository by name must refuse
        an unsubscribed name the same way.
        """
        repo = await self._store.by_name(full_name)
        if repo is None:
            raise RepositoryNotFoundError(f"Repository '{full_name}' is not tracked")
        return repo

    async def _credential_for(self, ref: int | None) -> Any | None:
        """The credential a call should use, or ``None`` for anonymous.

        The ambient credential wins over ``ref``: in a single-PAT deployment
        every repository is bound to it, and the caller has no id to pass because
        the id belongs to the deployment rather than to the request.
        """
        if self._credential is not None:
            return self._credential
        if ref is None:
            return None
        from ..credentials import get_provider

        # provider.resolve() reads a credential model; borrow a scope for it.
        async with self.connection():
            return await get_provider(self._kind).resolve(ref)

    async def _bind(self, repo: AsyncRepository, credential: Any, ref: int | None) -> None:
        """Record that ``credential`` answers for ``repo``.

        A binding points at a row, so a credential that carries no provider pair
        cannot be bound -- that is a deployment mistake, not a caller error.
        """
        kind = getattr(credential, "kind", "") or self._kind
        provider_ref = getattr(credential, "ref", None)
        if provider_ref is None:
            provider_ref = ref
        if not kind or provider_ref is None:
            raise ValidationError(
                "The credential carries no provider pair, so it cannot be bound "
                "to a repository; resolve it from a provider or pass its id."
            )
        await self._store.bind(repo.id or 0, kind, provider_ref)

    async def _repo_info(self, credential: Any | None, full_name: str) -> Mapping[str, Any]:
        """Read repository metadata, explaining a 404 in the caller's terms.

        "Not publicly readable" and "not covered by this credential" are
        different operator mistakes, and an anonymous subscription of a private
        repository is the first one.
        """
        try:
            return await self._repositories.get_repo_info(full_name, credential=credential)
        except GithubAPIError as exc:
            if exc.status_code != 404:
                raise map_api_error(exc) from exc
            if credential is None:
                raise RepositoryNotFoundError(
                    f"Repository '{full_name}' is not publicly readable; "
                    "an anonymous subscription cannot cover a private "
                    "repository. Bind a credential instead."
                ) from exc
            raise RepositoryNotFoundError(
                f"Repository '{full_name}' is not accessible with credential "
                f"'{getattr(credential, 'identity', '') or 'unknown'}' -- it may "
                "not cover this repository, or the repository does not exist."
            ) from exc
        except GhatError as exc:
            raise map_api_error(exc) from exc

    async def _refresh_workflows(
        self, repo: AsyncRepository, *, strict: bool = True
    ) -> list[AsyncWorkflow]:
        """Read a repository's workflows from GitHub and store them.

        Args:
            repo: The tracked repository.
            strict: Re-raise a GitHub error instead of answering with an empty
                list. Subscribing is tolerant -- the subscription exists either
                way; an explicit refresh is not, because the caller asked.
        """
        try:
            remote = await self._repositories.get_repo_workflows(repo.full_name)
        except GhatError as exc:
            if strict:
                raise map_api_error(exc) from exc
            logger.warning("Could not refresh workflows for '%s': %s", repo.full_name, exc)
            return []

        workflows = await self._store.store_workflows(repo, remote)
        logger.info("Refreshed %d workflow(s) for '%s'", len(workflows), repo.full_name)
        return workflows

    async def _ensure_hook(self, full_name: str, url: str, secret: str) -> Mapping[str, Any] | None:
        """Make the hook for this callback URL sign with ``secret``.

        A hook that already points here is **updated**, not skipped: GitHub never
        returns a hook's secret, so an existing hook still carries whatever it
        was made with, and leaving it alone would mean our stored secret and
        GitHub's disagree forever -- every delivery refused as
        ``signature_failed`` with nothing to point at. Updating is also the only
        way to bring a hand-made hook under management.

        Returns what GitHub answered, or ``None`` when the update reported no id.
        """
        for hook in await self._webhooks.list_webhooks(full_name):
            config = hook.get("config")
            if not isinstance(config, Mapping) or str(config.get("url") or "") != url:
                continue
            hook_id = int(hook.get("id") or 0)
            if not hook_id:
                continue
            updated = await self._webhooks.update_webhook(
                full_name,
                hook_id,
                {
                    "url": url,
                    "content_type": "json",
                    "secret": secret,
                    "events": list(DEFAULT_WEBHOOK_EVENTS),
                },
            )
            logger.info("Updated the webhook of '%s' with its own secret", full_name)
            return updated

        created = await self._webhooks.create_webhook(
            full_name,
            {
                "url": url,
                "content_type": "json",
                "secret": secret,
                "events": list(DEFAULT_WEBHOOK_EVENTS),
            },
        )
        logger.info("Created webhook for '%s'", full_name)
        return created

    async def _register_secret(
        self,
        repo: AsyncRepository,
        supplied: str | None,
        create_webhook: bool,
        webhook_url: str | None,
    ) -> AsyncRepoWebhookSecret:
        """Record the repository's secret, and push it to GitHub when asked.

        Three outcomes, and the state says which one happened:

        * supplied by the caller -- it is already on GitHub, so ``unknown``
          (we know the value but did not put it there);
        * generated and pushed -- ``pushed``;
        * generated and not pushed -- ``pending_user``, and the caller is
          responsible for showing it once, because GitHub never returns it.

        Pushing needs the Administration **write** permission, which the probe
        cannot measure apart from the read half. A refusal here is therefore a
        normal outcome, not an error: the secret stays ``pending_user`` and the
        operator pastes it.
        """
        secret = _clean_str(supplied) or AsyncRepoWebhookSecret.generate_secret()
        url = _clean_str(webhook_url) or _clean_str(self._webhook_url)

        state = STATE_UNKNOWN if _clean_str(supplied) else STATE_PENDING_USER
        async with self.connection():
            record = await AsyncRepoWebhookSecret.set(repo.id or 0, secret, state=state)
        self._secrets_changed()

        if not create_webhook:
            return record
        if not url:
            raise ValidationError(
                "Webhook creation needs a callback URL; set GHAT_WEBHOOK_URL or pass one"
            )
        try:
            created = await self._ensure_hook(repo.full_name, url, secret)
        except GhatError as exc:
            logger.warning(
                "Could not create the webhook of '%s' (%s); the secret is registered "
                "and waits for the operator to paste it",
                repo.full_name,
                type(exc).__name__,
            )
            return record
        hook_id = int((created or {}).get("id") or 0) or None
        if hook_id is None:
            # GitHub answered without a hook id, so nothing can be said to have
            # been pushed. Claiming ``pushed`` here would tell the operator there
            # is nothing left to do when the secret may not be on GitHub at all.
            logger.warning(
                "GitHub accepted the hook write for '%s' without returning an id; "
                "leaving the secret as pending",
                repo.full_name,
            )
            return record
        async with self.connection():
            record = await AsyncRepoWebhookSecret.set(
                repo.id or 0, secret, state=STATE_PUSHED, webhook_id=hook_id
            )
        self._secrets_changed()
        return record

    async def rotate_secret(
        self, full_name: str, create_webhook: bool = False
    ) -> AsyncRepoWebhookSecret:
        """Replace a repository's secret with a fresh one, and optionally push it.

        Rotation is the only way to take over an existing hook: GitHub never
        returns a hook's secret, so the current value cannot be read back.
        """
        repo = await self._store.by_name(full_name)
        if repo is None:
            raise RepositoryNotFoundError(f"Repository '{full_name}' is not tracked")
        return await self._register_secret(repo, None, create_webhook, None)

    async def webhook_status(self, full_name: str) -> WebhookStatusView:
        """What is registered for a repository, without exposing the secret."""
        repo = await self._store.by_name(full_name)
        if repo is None:
            raise RepositoryNotFoundError(f"Repository '{full_name}' is not tracked")
        async with self.connection():
            record = await AsyncRepoWebhookSecret.for_repository(repo.id or 0)
        if record is None:
            return WebhookStatusView(
                repository=repo.full_name,
                configured=False,
                hint=(
                    "No webhook secret is registered, so deliveries for this "
                    "repository are refused. Run: webhook rotate-secret --name "
                    f"{repo.full_name}"
                ),
            )
        return WebhookStatusView(
            repository=repo.full_name,
            configured=True,
            state=record.state,
            webhook_id=record.webhook_id,
            pending=record.pending,
            updated_at=record.updated_at,
        )

    async def reveal_secret(self, full_name: str) -> str:
        """The repository's secret, for the one moment an operator can see it.

        Separate from :meth:`webhook_status` on purpose: a status read must never
        carry the value, and a method that only a display path calls makes the
        disclosure visible in review. GitHub never returns a hook's secret, so
        this is the only chance to copy a generated one.
        """
        repo = await self._store.by_name(full_name)
        if repo is None:
            raise RepositoryNotFoundError(f"Repository '{full_name}' is not tracked")
        async with self.connection():
            record = await AsyncRepoWebhookSecret.for_repository(repo.id or 0)
        if record is None:
            raise ValidationError(f"No webhook secret is registered for '{full_name}'")
        return record.secret

    async def reconcile_webhooks(self, full_name: str | None = None) -> list[dict[str, Any]]:
        """Ensure every tracked repository's hook points at this service.

        New subscriptions already register their hook. This is the one-shot
        repair path for drift: a hook deleted by hand, a callback URL that
        moved, or an inactive hook. It reuses the stored secret -- never a new
        one -- so an existing delivery channel keeps verifying the same key.
        """
        if full_name:
            repo = await self._store.by_name(full_name)
            repositories = [repo] if repo is not None else []
        else:
            repositories = await self.list_repositories()
        results: list[dict[str, Any]] = []
        for repo in repositories:
            async with self.connection():
                record = await AsyncRepoWebhookSecret.for_repository(repo.id or 0)
            if record is None:
                results.append(
                    {
                        "repository": repo.full_name,
                        "state": "no_secret",
                        "hint": f"No webhook secret is registered for '{repo.full_name}'",
                    }
                )
                continue
            try:
                await self._register_secret(repo, record.secret, True, None)
            except GhatError as exc:  # noqa: BLE001 - one repo must not stop the rest
                results.append(
                    {
                        "repository": repo.full_name,
                        "state": "failed",
                        "error": str(exc),
                    }
                )
                continue
            status = await self.webhook_status(repo.full_name)
            results.append(
                {
                    "repository": repo.full_name,
                    "state": status.state or "unknown",
                    "webhook_id": status.webhook_id,
                }
            )
        return results

    async def _delete_own_hooks(self, repo: AsyncRepository) -> None:
        """Remove the hooks whose callback URL is this service's own.

        Best effort: a GitHub failure must not stop the local teardown, or the
        orphaned subscription could never be removed.
        """
        prefix = _clean_str(self._webhook_url)
        if not prefix:
            logger.debug("No webhook URL configured; keeping remote hooks of '%s'", repo.full_name)
            return

        try:
            for hook in await self._webhooks.list_webhooks(repo.full_name):
                config = hook.get("config")
                url = str(config.get("url") or "") if isinstance(config, Mapping) else ""
                hook_id = int(hook.get("id") or 0)
                if url.startswith(prefix) and hook_id:
                    await self._webhooks.delete_webhook(repo.full_name, hook_id)
                    logger.info("Deleted webhook %s of '%s'", hook_id, repo.full_name)
        except GhatError as exc:
            logger.warning("Could not delete webhooks of '%s': %s", repo.full_name, exc)


# -- the rows the flows above are built from ------------------------------


class RepositoryData(DatabaseConnectionMixin):
    """Repositories, their credential bindings, and their cached workflows."""

    def __init__(
        self,
        *,
        runs_data: RunData | None = None,
        database: Any = None,
    ) -> None:
        """Build the row layer.

        Args:
            runs_data: The run row layer, which owns the workflow upsert shared
                by both controllers. A private instance keeps existing callers
                of ``RepositoryData()`` working.
            database: The pool each method borrows a connection from; absent in
                the tests, which bind the models to a backend instead.
        """
        super().__init__(database=database)
        self._runs_data = runs_data or RunData(database=database)

    async def by_name(self, full_name: str) -> AsyncRepository | None:
        """The tracked repository called ``full_name``, or ``None``."""
        async with self.connection():
            return await AsyncRepository.find_by_full_name(full_name)

    async def by_github_id(self, github_repo_id: int) -> AsyncRepository | None:
        """The tracked repository with this GitHub id, or ``None``.

        A webhook payload names the repository by id and full name; the id is the
        stable one across renames.
        """
        async with self.connection():
            return await AsyncRepository.find_by_github_id(github_repo_id)

    async def by_id(self, repository_id: int) -> AsyncRepository | None:
        """The tracked repository with this local id, or ``None``."""
        async with self.connection():
            return await AsyncRepository.find_one(AsyncRepository.c.id == repository_id)

    async def list_all(self, *, limit: int = 200, offset: int = 0) -> list[AsyncRepository]:
        """Subscribed repositories, oldest first.

        The operator path: unowned (legacy) rows are included.
        """
        async with self.connection():
            return await (
                AsyncRepository.query()
                .order_by((AsyncRepository.c.id, "ASC"))
                .limit(limit)
                .offset(offset)
                .all()
            )

    async def list_for_user(
        self, user_id: int, *, limit: int = 200, offset: int = 0
    ) -> list[AsyncRepository]:
        """The repositories one user registered, oldest first.

        Read through the access relation, not an owner column: the repository
        row is global and may serve several users. A user with no registration
        gets an empty list, while the operator path still sees every row.
        """
        async with self.connection():
            repository_ids = await AsyncUserRepository.repository_ids_for(user_id)
            if not repository_ids:
                return []
            return await (
                AsyncRepository.query()
                .where(AsyncRepository.c.id.in_(repository_ids))
                .order_by((AsyncRepository.c.id, "ASC"))
                .limit(limit)
                .offset(offset)
                .all()
            )

    async def is_registered(self, user_id: int, repo: AsyncRepository) -> bool:
        """Whether this user registered access to ``repo``."""
        if repo.id is None:
            return False
        async with self.connection():
            return await AsyncUserRepository.is_registered(user_id, repo.id)

    async def count(self) -> int:
        """How many repositories are subscribed."""
        async with self.connection():
            return await AsyncRepository.query().count()

    async def bound_ids(self) -> set[int]:
        """Ids of the repositories that answer with a credential of their own.

        A repository absent from the set reads anonymously, which a public
        repository supports -- so this is a fact to report, not a fault.
        """
        async with self.connection():
            rows = await (
                AsyncRepositoryBinding.query().select(AsyncRepositoryBinding.c.repository_id).all()
            )
            return {row.repository_id for row in rows}

    async def store(self, payload: Mapping[str, object], full_name: str) -> AsyncRepository:
        """Store a repository from values a service produced, or return its row.

        Idempotent by ``full_name``: subscribing twice returns the row the first
        call stored, because the operator's declaration wins over whatever
        GitHub reports later.
        """
        async with self.connection():
            values = GithubPayloads.repository(payload, full_name)
            name = values["full_name"]
            existing = await AsyncRepository.find_by_full_name(name)
            if existing is not None:
                return existing
            repository, _ = await AsyncRepository.find_one_or_create(
                defaults=values, full_name=name
            )
            return repository

    async def bind(self, repository_id: int, kind: str, ref: int) -> None:
        """Record that the credential ``(kind, ref)`` answers for this repository.

        Replaces any previous binding: one repository is answered by one
        credential, and "changed its mind" is the same write as "bound".
        """
        async with self.connection():
            await AsyncRepositoryBinding.bind(repository_id, kind, ref)

    async def unbind(self, repository_id: int) -> bool:
        """Drop the repository's binding, answering whether there was one.

        The repository itself stays subscribed; from here it reads anonymously,
        which a public repository supports.
        """
        async with self.connection():
            return await AsyncRepositoryBinding.unbind(repository_id)

    async def remove(self, repo: AsyncRepository) -> None:
        """Delete a subscription and everything cached under it.

        The cascade (workflows, runs, jobs, steps, logs, the binding) is the
        model's: it is all local, and it must complete even when GitHub cannot be
        reached.
        """
        async with self.connection():
            await repo.unsubscribe()

    async def workflows_of(self, repository_ids: Sequence[int]) -> dict[int, list[AsyncWorkflow]]:
        """Each repository's cached workflows, in one query.

        A repository with nothing cached is absent from the mapping rather than
        present with an empty list: "never synced" and "has no workflows" are
        different answers, and only the caller can decide which one to ask
        GitHub about.
        """
        async with self.connection():
            ids = [repository_id for repository_id in repository_ids if repository_id]
            if not ids:
                return {}

            rows = await AsyncWorkflow.query().where(AsyncWorkflow.c.repository_id.in_(ids)).all()
            by_repo: dict[int, list[AsyncWorkflow]] = {}
            for workflow in rows:
                by_repo.setdefault(workflow.repository_id, []).append(workflow)
            for workflows in by_repo.values():
                workflows.sort(key=lambda workflow: workflow.id or 0)
            return by_repo

    async def workflows(self, repo: AsyncRepository) -> list[AsyncWorkflow]:
        """The cached workflows of ``repo``."""
        async with self.connection():
            return await AsyncWorkflow.for_repository(repo.id or 0).all()

    async def workflow(self, repo: AsyncRepository, reference: str) -> AsyncWorkflow:
        """The repository's workflow matching ``reference``.

        The matching itself is the model's: a path, a file name, a display name
        or a numeric id, in that order.

        Raises:
            WorkflowNotFoundError: Nothing matches; the message lists what the
                repository does have.
        """
        async with self.connection():
            return await AsyncWorkflow.resolve(repo.id or 0, reference)

    async def store_workflow(
        self, repo: AsyncRepository, payload: Mapping[str, object]
    ) -> AsyncWorkflow:
        """Store or refresh one workflow from a GitHub payload.

        Delegated to the run row layer: adopting a run needs the same upsert, and
        a copy here would be a copy that drifts.
        """
        async with self.connection():
            return await self._runs_data.store_workflow(repo, payload)

    async def store_workflows(
        self, repo: AsyncRepository, payloads: Sequence[Mapping[str, object]]
    ) -> list[AsyncWorkflow]:
        """Store or refresh a batch of workflows, keeping the payload order."""
        async with self.connection():
            return [await self.store_workflow(repo, payload) for payload in payloads]
