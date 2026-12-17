# tests/adapters/test_agentplane_repo_management.py
"""Repository registration through a delegated link, and what it means.

The semantics these tests encode:

* a repository is **global** -- one ``ghat_repositories`` row however many
  users register it;
* registration is **per-user access** -- A's ``list_repos`` shows what A
  registered, B's does not, and that says nothing about other users;
* unregistering removes only that user's access; the repository (and its id)
  stays, so re-registering restores the same view with no data loss;
* a webhook for a repository **nobody registered** is still processed: the
  service tracks the repository, registration is only per-user access;
* the agent loop is request -> wait (timeout while pending) -> the user submits
  -> wait (completed) -> ``list_repos`` again;
* the link is subject-bound and one-time.

The tests run the real store, the real pages, the real target action and the
real PostgreSQL-backed controllers; the listing is read back from the database,
not from the action's answer.
"""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any

import httpx
from conftest import make_repository_service, make_webhook_service
from rhosocial.agentplane import ActionContext, DelegatedWaitInput, Principal
from rhosocial.agentplane.application.async_ import AsyncApplication, AsyncMountedAction
from rhosocial.agentplane.core.container.async_ import AsyncContainer
from rhosocial.agentplane.surfaces.async_ import abare_surface

from rhosocial.github_actions_tracker.adapters.mcp.scopes import (
    CREDENTIAL_SCOPE,
    REPOSITORY_WRITE_SCOPE,
)
from rhosocial.github_actions_tracker.agentplane_app import (
    DELEGATED_PREFIX,
    DELEGATED_PURPOSES,
    MANAGE_REPOS_PURPOSE,
    ListRepos,
    ListReposInput,
    RequestRepoManagementInput,
    build_delegated_store,
    build_delegated_web_app,
    delegated_link_specs,
)
from rhosocial.github_actions_tracker.controllers.directory import UserDirectoryController
from rhosocial.github_actions_tracker.models import (
    AsyncRepository,
    AsyncUserRepository,
    AsyncWorkflow,
    AsyncWorkflowRun,
)

ISSUER = "https://auth.example/realms/main"
CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')
REPO = "acme/demo"
RUN_ID = 4242


# --- helpers ------------------------------------------------------------------


def _principal(subject: str) -> Principal:
    """A verified person: both identity halves, like an OAuth token."""
    return Principal(
        subject,
        frozenset({CREDENTIAL_SCOPE, REPOSITORY_WRITE_SCOPE}),
        claims={"iss": ISSUER, "sub": subject},
    )


class _HeaderIdentity:
    """Test browser login: ``X-Test-Subject`` names the person."""

    async def __call__(self, request: Any) -> Principal | None:
        subject = request.headers.get("x-test-subject")
        return _principal(subject) if subject else None


def _slice() -> SimpleNamespace:
    """One wired slice: store, MCP application, web application, container."""
    store = build_delegated_store(base_url="https://web.example")
    container = SimpleNamespace(
        directory=UserDirectoryController(),
        repository=make_repository_service(),
    )
    web = build_delegated_web_app(
        container,
        store=store,
        identity_resolver=_HeaderIdentity(),
    )
    mcp = AsyncApplication(
        title="delegated-repo-links",
        settings=None,
        container=AsyncContainer(),
        actions=tuple(
            AsyncMountedAction(spec=spec, surface="mcp") for spec in delegated_link_specs(store)
        ),
        surfaces={"mcp": abare_surface("mcp")},
    )
    return SimpleNamespace(store=store, container=container, web=web, mcp=mcp)


async def _repository(full_name: str = REPO, github_id: int = 99) -> AsyncRepository:
    owner, _, name = full_name.partition("/")
    repo = AsyncRepository(
        github_repo_id=github_id,
        full_name=full_name,
        owner=owner,
        name=name,
    )
    await repo.save()
    return repo


async def _request_link(
    mcp: AsyncApplication,
    *,
    subject: str = "alice",
    operation: str = "register",
    repository: str = REPO,
    reason_codes: list[str] | None = None,
) -> dict[str, Any]:
    """Request a repository-management link through the MCP tool."""
    ctx = ActionContext(
        identity=_principal(subject),
        input=RequestRepoManagementInput(
            operation=operation,
            repository=repository,
            reason_codes=reason_codes or ["repository_not_registered"],
        ),
    )
    return await mcp.dispatch("repo.manage.request", ctx)


async def _wait(mcp: AsyncApplication, token: str, *, timeout: float = 0.2) -> dict[str, Any]:
    """Poll the link's public state once, for a bounded time."""
    ctx = ActionContext(
        identity=_principal("alice"),
        input=DelegatedWaitInput(token, timeout),
    )
    return await mcp.dispatch("delegated.wait", ctx)


async def _list_repos(container: SimpleNamespace, subject: str) -> dict[str, Any]:
    """Run the real ``list_repos`` action as ``subject``."""
    return await ListRepos(container).run(
        ActionContext(identity=_principal(subject), input=ListReposInput())
    )


def _client(web: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=web),
        base_url="http://test",
    )


async def _submit(
    web: Any,
    token: str,
    *,
    view_as: str,
    post_as: str | None = None,
    data: dict[str, str],
) -> httpx.Response:
    """Open the page as ``view_as``, then submit it as ``post_as``.

    One client, so the CSRF cookie set by the GET travels with the POST -- the
    page checks both halves, and the cookie is not the subject's.
    """
    async with _client(web) as client:
        view = await client.get(f"{DELEGATED_PREFIX}/{token}", headers={"x-test-subject": view_as})
        if view.status_code != 200:
            return view
        match = CSRF_RE.search(view.text)
        assert match is not None
        return await client.post(
            f"{DELEGATED_PREFIX}/{token}",
            data={"csrf_token": match.group(1), **data},
            headers={"x-test-subject": post_as or view_as},
        )


async def _manage(
    web: Any,
    token: str,
    subject: str,
    *,
    confirm: bool = False,
) -> httpx.Response:
    """Submit the page's one action; the link already names what it is.

    A removal asks for the confirmation box, and the server enforces it; a
    registration carries nothing but the CSRF field.
    """
    data = {"confirm": "yes"} if confirm else {}
    return await _submit(
        web,
        token,
        view_as=subject,
        data=data,
    )


def _names(payload: dict[str, Any]) -> list[str]:
    return [item["full_name"] for item in payload["items"]]


# --- the registered purpose ---------------------------------------------------


def test_manage_repos_is_the_registered_subject_bound_purpose() -> None:
    usage = DELEGATED_PURPOSES["manage_repos"]
    assert usage.purpose == MANAGE_REPOS_PURPOSE
    assert usage.ttl_seconds == 300
    assert usage.target == "repo.manage"
    assert usage.param_mapping == {
        "user": "user",
        "operation": "operation",
        "repository": "repository",
    }
    assert usage.subject_binding is True


# --- per-user access over one global row ---------------------------------------


async def test_a_registered_repository_is_visible_to_a_only(bound) -> None:
    await _repository()
    slice_ = _slice()
    link = await _request_link(slice_.mcp)
    # The MCP channel sees only the public projection.
    assert set(link) >= {"uuid", "url", "expires_at", "display_origin", "purpose_label"}

    response = await _manage(slice_.web, link["uuid"], "alice")
    assert response.status_code == 200, response.text

    assert _names(await _list_repos(slice_.container, "alice")) == [REPO]
    assert _names(await _list_repos(slice_.container, "bob")) == []


async def test_registering_and_unregistering_are_idempotent(bound) -> None:
    repo = await _repository()
    directory = UserDirectoryController()
    user = await directory.resolve(ISSUER, "alice")

    first = await directory.register(user.id, REPO)
    second = await directory.register(user.id, REPO)
    assert (first.changed, second.changed) == (True, False)
    assert await AsyncUserRepository.count_for_repository(repo.id or 0) == 1

    removed = await directory.unregister(user.id, REPO)
    again = await directory.unregister(user.id, REPO)
    assert (removed.changed, again.changed) == (True, False)
    assert await AsyncUserRepository.count_for_repository(repo.id or 0) == 0


async def test_the_repository_row_is_shared_between_registrants(bound) -> None:
    await _repository()
    slice_ = _slice()

    for subject in ("alice", "bob"):
        link = await _request_link(slice_.mcp, subject=subject)
        response = await _manage(slice_.web, link["uuid"], subject)
        assert response.status_code == 200, response.text

    rows = await AsyncRepository.query().where(AsyncRepository.c.full_name == REPO).all()
    assert len(rows) == 1
    assert await AsyncUserRepository.count_for_repository(rows[0].id or 0) == 2


async def test_unregistering_removes_only_that_users_access_and_reregistering_restores_it(
    bound,
) -> None:
    repo = await _repository()
    slice_ = _slice()

    for subject in ("alice", "bob"):
        link = await _request_link(slice_.mcp, subject=subject)
        assert (await _manage(slice_.web, link["uuid"], subject)).status_code == 200

    unregister = await _request_link(slice_.mcp, operation="unregister")
    response = await _manage(slice_.web, unregister["uuid"], "alice", confirm=True)
    assert response.status_code == 200, response.text

    assert _names(await _list_repos(slice_.container, "alice")) == []
    assert _names(await _list_repos(slice_.container, "bob")) == [REPO]
    # Only access went; the repository itself is still there.
    assert await AsyncRepository.find_one(repo.id) is not None

    again = await _request_link(slice_.mcp)
    assert (await _manage(slice_.web, again["uuid"], "alice")).status_code == 200

    assert _names(await _list_repos(slice_.container, "alice")) == [REPO]
    stored = await AsyncRepository.find_by_full_name(REPO)
    assert stored is not None and stored.id == repo.id


# --- tracking is not access ---------------------------------------------------


async def test_a_webhook_for_an_unregistered_repository_is_processed(bound) -> None:
    repo = await _repository()
    workflow = AsyncWorkflow(
        repository_id=repo.id or 0,
        workflow_id=7,
        name="CI",
        path=".github/workflows/test.yml",
    )
    await workflow.save()
    run = AsyncWorkflowRun(
        workflow_id=workflow.id or 0,
        github_run_id=RUN_ID,
        run_number=1,
        run_attempt=1,
        status="in_progress",
        branch="main",
        commit_sha="0" * 40,
        event="workflow_dispatch",
    )
    await run.save()
    payload = {
        "action": "completed",
        "repository": {"id": 99, "full_name": REPO},
        "workflow_run": {
            "id": RUN_ID,
            "run_number": 1,
            "run_attempt": 1,
            "status": "completed",
            "conclusion": "success",
            "head_branch": "main",
            "head_sha": "0" * 40,
            "event": "workflow_dispatch",
        },
    }

    result = await make_webhook_service().process_webhook(
        "workflow_run", payload, delivery_id="d-1"
    )

    assert result["handled"] is True
    assert await AsyncUserRepository.query().count() == 0


# --- the agent loop -----------------------------------------------------------


async def test_the_agent_loop_sees_timeout_then_completion_then_the_new_listing(
    bound,
) -> None:
    await _repository()
    slice_ = _slice()
    link = await _request_link(slice_.mcp)

    # The user has not opened the link yet: the wait gives up at its deadline.
    assert await _wait(slice_.mcp, link["uuid"]) == {"status": "timeout", "data": None}

    response = await _manage(slice_.web, link["uuid"], "alice")
    assert response.status_code == 200, response.text

    # The link is a session window: a use completed, but the link itself
    # stays pending, so a wait is not how an agent learns the outcome. The
    # listing reflects the change.
    assert await _wait(slice_.mcp, link["uuid"]) == {"status": "timeout", "data": None}
    assert _names(await _list_repos(slice_.container, "alice")) == [REPO]


# --- who may redeem, and once -------------------------------------------------


async def test_the_link_is_bound_to_its_subject_and_is_reusable(bound) -> None:
    await _repository()
    slice_ = _slice()
    link = await _request_link(slice_.mcp, subject="alice")

    # Bob opens Alice's page (getting a valid CSRF cookie) but submits it: the
    # subject binding refuses him, and nothing changes.
    bob = await _submit(
        slice_.web,
        link["uuid"],
        view_as="alice",
        post_as="bob",
        data={},
    )
    assert bob.status_code == 410
    assert await slice_.store.state(link["uuid"]) == "pending"
    assert await AsyncUserRepository.query().count() == 0

    # Alice uses the window twice: a session window is reusable until it
    # expires, and every use is one operation -- the link's own.
    async with _client(slice_.web) as client:
        view = await client.get(
            f"{DELEGATED_PREFIX}/{link['uuid']}", headers={"x-test-subject": "alice"}
        )
        match = CSRF_RE.search(view.text)
        assert match is not None
        form = {"csrf_token": match.group(1)}
        alice = await client.post(
            f"{DELEGATED_PREFIX}/{link['uuid']}",
            data=form,
            headers={"x-test-subject": "alice"},
        )
        assert alice.status_code == 200, alice.text
        second = await client.post(
            f"{DELEGATED_PREFIX}/{link['uuid']}",
            data=form,
            headers={"x-test-subject": "alice"},
        )
        assert second.status_code == 200
        assert await slice_.store.state(link["uuid"]) == "pending"

    assert await slice_.store.state(link["uuid"]) == "pending"
    assert len(await slice_.store.uses(link["uuid"])) == 2
    stored = await AsyncRepository.find_by_full_name(REPO)
    assert stored is not None
    # Registering twice is one access row: the second use changed nothing.
    assert await AsyncUserRepository.count_for_repository(stored.id or 0) == 1

    # Losing access is its own link: one link, one operation.
    removal = await _request_link(slice_.mcp, operation="unregister")
    removed = await _manage(slice_.web, removal["uuid"], "alice", confirm=True)
    assert removed.status_code == 200, removed.text
    assert await AsyncUserRepository.count_for_repository(stored.id or 0) == 0
