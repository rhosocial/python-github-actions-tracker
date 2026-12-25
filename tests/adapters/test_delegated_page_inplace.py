# tests/adapters/test_delegated_page_inplace.py
"""The delegated page's in-place submission, without a database.

What this file covers is the adapter seam: the tracker's routes, page subclass
and templates answering a ``fetch`` with the JSON contract, the no-JS HTML
fallback, and the fact that a second submission reads the state it reached
instead of reopening the one-time URL. The credential controller is faked
because the point is not the row it writes -- ``test_agentplane_delegated``
covers that end to end against PostgreSQL.
"""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any

import httpx
from rhosocial.agentplane import (
    ActionContext,
    Principal,
    ReauthenticationRequired,
)
from rhosocial.agentplane.security.delegated.store.async_ import (
    AsyncInMemoryDelegatedLinkStore,
)

from rhosocial.github_actions_tracker.adapters.mcp.scopes import CREDENTIAL_SCOPE
from rhosocial.github_actions_tracker.adapters.web.security import SecurityHeaders
from rhosocial.github_actions_tracker.agentplane_app import (
    ADD_PAT_PURPOSE,
    ADD_PAT_USAGE,
    DELEGATED_PREFIX,
    MANAGE_REPOS_PURPOSE,
    MANAGE_REPOS_USAGE,
    UPDATE_PAT_PURPOSE,
    UPDATE_PAT_USAGE,
    build_delegated_web_app,
    no_step_up,
)

ISSUER = "https://auth.example/realms/main"
NEW_TOKEN = "ghp_in_place_token"
CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')
JSON_HEADERS = {"Accept": "application/json"}

#: What the confirmation page's fetch reads; every key is always present.
JSON_KEYS = {
    "state",
    "decision",
    "error_code",
    "error_message",
    "purpose",
    "redirect",
    "csrf_token",
    "note",
}


class _Directory:
    """Identity lookup with no storage: every subject is a known, active user."""

    def __init__(self) -> None:
        self.changes: list[tuple[str, int, str]] = []
        #: The names this user is registered to; the page reads them back.
        self.repositories: set[str] = {"alice/one"}

    async def resolve(self, issuer: str, subject: str) -> Any:
        return SimpleNamespace(id=1, is_disabled=False)

    async def find(self, issuer: str, subject: str) -> Any:
        return SimpleNamespace(id=1)

    async def register(self, user_id: int, repository: str) -> Any:
        self.changes.append(("register", user_id, repository))
        self.repositories.add(repository)
        return SimpleNamespace(
            operation="register",
            repository=repository,
            registered=True,
            changed=True,
            registered_repositories=len(self.repositories),
        )

    async def unregister(self, user_id: int, repository: str) -> Any:
        self.changes.append(("unregister", user_id, repository))
        removed = repository in self.repositories
        self.repositories.discard(repository)
        return SimpleNamespace(
            operation="unregister",
            repository=repository,
            registered=False,
            changed=removed,
            registered_repositories=len(self.repositories),
        )


class _Tokens:
    """The one writer the ``pat.update`` target calls, recorded for assertions."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def rotate_token_for_user(
        self,
        *,
        name: str,
        token: str,
        user_id: int,
        expires_at: Any = None,
    ) -> Any:
        self.calls.append({"op": "rotate", "name": name, "token": token, "user_id": user_id})
        return SimpleNamespace(name=name)

    async def add_token_for_user(
        self,
        *,
        name: str,
        token: str,
        user_id: int,
        expires_at: Any = None,
    ) -> Any:
        self.calls.append({"op": "add", "name": name, "token": token, "user_id": user_id})
        return SimpleNamespace(name=name)

    async def capabilities(self, name: str, probe_repo: str | None = None) -> Any:
        self.calls.append({"op": "capabilities", "name": name, "probe_repo": probe_repo})
        return {}


class _Repositories:
    def __init__(self, directory: _Directory) -> None:
        self._directory = directory

    async def list_repositories_for_user(self, user_id: int) -> list[Any]:
        return [SimpleNamespace(full_name=name) for name in sorted(self._directory.repositories)]


class _Identity:
    """Test browser login: ``X-Test-Subject`` names the person."""

    async def __call__(self, request: Any) -> Principal | None:
        subject = request.headers.get("x-test-subject")
        if not subject:
            return None
        return Principal(
            subject,
            frozenset({CREDENTIAL_SCOPE}),
            claims={"iss": ISSUER, "sub": subject},
        )


class _Slice:
    def __init__(self, *, step_up: Any = no_step_up) -> None:
        self.store = AsyncInMemoryDelegatedLinkStore(
            base_url="https://web.example",
            usages=(UPDATE_PAT_USAGE, ADD_PAT_USAGE, MANAGE_REPOS_USAGE),
        )
        self.tokens = _Tokens()
        directory = _Directory()
        self.container = SimpleNamespace(
            token=self.tokens,
            directory=directory,
            repository=_Repositories(directory),
        )
        self.web = build_delegated_web_app(
            self.container,
            store=self.store,
            step_up=step_up,
            identity_resolver=_Identity(),
        )

    async def open(self, *, subject: str = "alice") -> Any:
        return await self.store.issue(
            purpose=UPDATE_PAT_PURPOSE,
            subject=subject,
            requester="mcp",
            reason_codes=["pat_expired"],
            credential_name="alice-pat",
        )


def _client(web: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=web), base_url="http://test")


def _csrf(html: str) -> str:
    match = CSRF_RE.search(html)
    assert match is not None
    return match.group(1)


async def _page(client: httpx.AsyncClient, token: str, subject: str = "alice") -> str:
    view = await client.get(f"{DELEGATED_PREFIX}/{token}", headers={"x-test-subject": subject})
    assert view.status_code == 200, view.text
    return view.text


async def test_the_delegated_page_states_its_response_policy() -> None:
    slice_ = _Slice()
    link = await slice_.open()

    async with _client(slice_.web) as client:
        response = await client.get(
            f"{DELEGATED_PREFIX}/{link.uuid}", headers={"x-test-subject": "alice"}
        )

    assert response.status_code == 200
    assert response.headers["content-security-policy"] == SecurityHeaders.CSP


async def test_the_page_asks_for_json_and_answers_in_place() -> None:
    slice_ = _Slice()
    link = await slice_.open()

    async with _client(slice_.web) as client:
        html = await _page(client, link.uuid)
        # The markup a browser needs for the in-place answer, and the no-JS
        # fallback that keeps the plain form working.
        assert "data-delegated-form" in html
        assert "data-delegated-status" in html
        # The submission script is the framework's shared file, not a copy.
        assert 'src="/static/agentplane/delegated.js"' in html
        assert "<noscript>" in html
        csrf = _csrf(html)

        first = await client.post(
            f"{DELEGATED_PREFIX}/{link.uuid}",
            data={"csrf_token": csrf, "token": NEW_TOKEN},
            headers={"x-test-subject": "alice", **JSON_HEADERS},
        )
        second = await client.post(
            f"{DELEGATED_PREFIX}/{link.uuid}",
            data={"csrf_token": csrf, "token": NEW_TOKEN},
            headers={"x-test-subject": "alice", **JSON_HEADERS},
        )

    assert first.status_code == 200, first.text
    assert first.headers["content-type"].startswith("application/json")
    answer = first.json()
    assert JSON_KEYS <= set(answer)
    assert answer["state"] == "completed"
    assert answer["decision"] == "approve"
    assert answer["purpose"] == UPDATE_PAT_PURPOSE
    assert answer["error_code"] is None
    assert answer["redirect"] is None
    # The typed value went browser -> action, and is not echoed back.
    assert NEW_TOKEN not in first.text

    assert second.status_code == 200, second.text
    assert second.json()["state"] == "completed"
    assert len(slice_.tokens.calls) == 1
    assert slice_.tokens.calls[0]["token"] == NEW_TOKEN
    assert await slice_.store.state(link.uuid) == "completed"


async def test_the_no_javascript_fallback_still_renders_the_answer() -> None:
    slice_ = _Slice()
    link = await slice_.open()

    async with _client(slice_.web) as client:
        csrf = _csrf(await _page(client, link.uuid))
        response = await client.post(
            f"{DELEGATED_PREFIX}/{link.uuid}",
            data={"csrf_token": csrf, "token": NEW_TOKEN},
            headers={"x-test-subject": "alice"},
        )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "Action completed" in response.text
    assert NEW_TOKEN not in response.text


async def test_a_json_csrf_refusal_redeems_nothing() -> None:
    slice_ = _Slice()
    link = await slice_.open()

    async with _client(slice_.web) as client:
        await _page(client, link.uuid)  # issues the cookie
        response = await client.post(
            f"{DELEGATED_PREFIX}/{link.uuid}",
            data={"token": NEW_TOKEN},
            headers={"x-test-subject": "alice", **JSON_HEADERS},
        )

    assert response.status_code == 403
    answer = response.json()
    assert answer["state"] == "failed"
    assert answer["error_code"] == "forbidden"
    assert "CSRF" in answer["error_message"]
    assert slice_.tokens.calls == []
    assert await slice_.store.state(link.uuid) == "pending"


async def test_the_json_answer_to_another_subject_reveals_nothing() -> None:
    slice_ = _Slice()
    link = await slice_.open()

    async with _client(slice_.web) as client:
        csrf = _csrf(await _page(client, link.uuid))
        response = await client.post(
            f"{DELEGATED_PREFIX}/{link.uuid}",
            data={"csrf_token": csrf, "token": NEW_TOKEN},
            headers={"x-test-subject": "bob", **JSON_HEADERS},
        )

    assert response.status_code == 410
    assert response.json()["state"] == "invalid"
    assert slice_.tokens.calls == []
    assert await slice_.store.state(link.uuid) == "pending"


async def test_a_json_step_up_carries_the_redirect_instead_of_a_303() -> None:
    from urllib.parse import quote

    async def step_up(ctx: ActionContext) -> None:
        raise ReauthenticationRequired(
            "fresh sign-in required",
            redirect_url="https://app.example/auth/step-up",
        )

    slice_ = _Slice(step_up=step_up)
    link = await slice_.open()

    async with _client(slice_.web) as client:
        csrf = _csrf(await _page(client, link.uuid))
        response = await client.post(
            f"{DELEGATED_PREFIX}/{link.uuid}",
            data={"csrf_token": csrf, "token": NEW_TOKEN},
            headers={"x-test-subject": "alice", **JSON_HEADERS},
        )

    assert response.status_code == 403
    answer = response.json()
    assert answer["state"] == "failed"
    assert answer["error_code"] == "reauthentication_required"
    assert answer["redirect"].startswith("https://app.example/auth/step-up?next=")
    assert quote(f"{DELEGATED_PREFIX}/{link.uuid}", safe="") in answer["redirect"]
    assert slice_.tokens.calls == []
    assert await slice_.store.state(link.uuid) == "pending"


async def test_the_result_read_is_json_and_repeatable() -> None:
    slice_ = _Slice()
    link = await slice_.open()

    async with _client(slice_.web) as client:
        csrf = _csrf(await _page(client, link.uuid))
        submit = await client.post(
            f"{DELEGATED_PREFIX}/{link.uuid}",
            data={"csrf_token": csrf, "token": NEW_TOKEN},
            headers={"x-test-subject": "alice", **JSON_HEADERS},
        )
        assert submit.status_code == 200, submit.text

        first = await client.get(
            f"{DELEGATED_PREFIX}/{link.uuid}/result",
            headers={"x-test-subject": "alice", **JSON_HEADERS},
        )
        second = await client.get(
            f"{DELEGATED_PREFIX}/{link.uuid}/result",
            headers={"x-test-subject": "alice", **JSON_HEADERS},
        )

    assert first.status_code == 200
    answer = first.json()
    assert answer["state"] == "completed"
    assert answer["note"] == "This purpose does not return a result."
    assert "result" not in answer
    assert second.status_code == 200
    assert second.json()["state"] == "completed"


async def test_the_repository_page_submits_one_operation_in_place() -> None:
    """One link, one operation: the form cannot name another destination."""
    slice_ = _Slice()
    link = await slice_.store.issue(
        purpose=MANAGE_REPOS_PURPOSE,
        subject="alice",
        requester="mcp",
        reason_codes=["access_change"],
        operation="register",
        repository="alice/two",
    )

    async with _client(slice_.web) as client:
        html = await _page(client, link.uuid)
        # Exactly one form, and it carries no destination to choose: the
        # operation and the repository came in the link.
        # The shared script names the selector; the markup carries the form once.
        assert html.split("<script>")[0].count("data-delegated-form") == 1
        assert 'name="operation"' not in html
        assert 'name="repository"' not in html
        assert "alice/two" in html

        response = await client.post(
            f"{DELEGATED_PREFIX}/{link.uuid}",
            data={"csrf_token": _csrf(html), "repository": "alice/three"},
            headers={"x-test-subject": "alice", **JSON_HEADERS},
        )

    assert response.status_code == 200, response.text
    answer = response.json()
    assert answer["state"] == "completed"
    assert answer["purpose"] == MANAGE_REPOS_PURPOSE
    # The destination the form tried to add was ignored: the link's own won.
    assert slice_.container.directory.changes == [("register", 1, "alice/two")]
    assert await slice_.store.state(link.uuid) == "pending"
    assert len(await slice_.store.uses(link.uuid)) == 1


async def test_the_add_pat_page_collects_alias_and_token_in_place() -> None:
    slice_ = _Slice()
    link = await slice_.store.issue(
        purpose=ADD_PAT_PURPOSE,
        subject="alice",
        requester="mcp",
        reason_codes=["pat_missing"],
    )

    async with _client(slice_.web) as client:
        html = await _page(client, link.uuid)
        assert 'name="credential_name"' in html
        assert ADD_PAT_PURPOSE in html
        csrf = _csrf(html)
        response = await client.post(
            f"{DELEGATED_PREFIX}/{link.uuid}",
            data={"csrf_token": csrf, "credential_name": "alice-new", "token": NEW_TOKEN},
            headers={"x-test-subject": "alice", **JSON_HEADERS},
        )

    assert response.status_code == 200, response.text
    answer = response.json()
    assert answer["state"] == "completed", answer
    assert answer["purpose"] == ADD_PAT_PURPOSE
    assert slice_.tokens.calls == [
        {"op": "add", "name": "alice-new", "token": NEW_TOKEN, "user_id": 1},
        {"op": "capabilities", "name": "alice-new", "probe_repo": "alice/one"},
    ]
    assert NEW_TOKEN not in response.text


async def test_the_added_pat_is_probed_against_a_registered_repository() -> None:
    """A user-owned credential is added without a probe; measure it afterwards.

    The first repository the user registered is the probe target. The add is
    never rolled back for a failed probe, but a successful one turns the
    credential's unknown ``can_write_actions`` into a measured answer.
    """
    slice_ = _Slice()
    slice_.container.directory.repositories.add("alice/one")
    link = await slice_.store.issue(
        purpose=ADD_PAT_PURPOSE,
        subject="alice",
        requester="mcp",
        reason_codes=["pat_missing"],
    )

    async with _client(slice_.web) as client:
        html = await _page(client, link.uuid)
        csrf = _csrf(html)
        response = await client.post(
            f"{DELEGATED_PREFIX}/{link.uuid}",
            data={"csrf_token": csrf, "credential_name": "alice-new", "token": NEW_TOKEN},
            headers={"x-test-subject": "alice", **JSON_HEADERS},
        )

    assert response.status_code == 200, response.text
    assert slice_.tokens.calls == [
        {"op": "add", "name": "alice-new", "token": NEW_TOKEN, "user_id": 1},
        {"op": "capabilities", "name": "alice-new", "probe_repo": "alice/one"},
    ]


# --- the reusable window answers with the state it left behind ----------------


async def _window_slice(
    *, operation: str = "unregister", repository: str = "alice/one"
) -> tuple[_Slice, Any]:
    slice_ = _Slice()
    link = await slice_.store.issue(
        purpose=MANAGE_REPOS_PURPOSE,
        subject="alice",
        requester="mcp",
        reason_codes=["access_change"],
        operation=operation,
        repository=repository,
    )
    return slice_, link


async def test_a_removal_without_its_confirmation_is_refused_and_spends_nothing() -> None:
    """`required` in the markup is a convenience; the adapter must also ask."""
    slice_, link = await _window_slice()

    async with _client(slice_.web) as client:
        csrf = _csrf(await _page(client, link.uuid))
        response = await client.post(
            f"{DELEGATED_PREFIX}/{link.uuid}",
            data={"csrf_token": csrf},
            headers={"x-test-subject": "alice", **JSON_HEADERS},
        )

    assert response.status_code == 400, response.text
    answer = response.json()
    assert answer["state"] == "failed"
    assert answer["error_code"] == "delegation.confirmation_required"
    assert answer["error_message"] == "Tick the confirmation box before removing access."
    # Nothing was written and the window still holds every use it had.
    assert slice_.container.directory.changes == []
    assert slice_.container.directory.repositories == {"alice/one"}
    assert await slice_.store.state(link.uuid) == "pending"
    assert len(await slice_.store.uses(link.uuid)) == 0


async def test_a_forged_removal_is_refused_as_forged_before_the_missing_tick() -> None:
    """CSRF is asked first: a request with neither is not told about the box."""
    slice_, link = await _window_slice()

    async with _client(slice_.web) as client:
        await _page(client, link.uuid)  # issues the cookie
        response = await client.post(
            f"{DELEGATED_PREFIX}/{link.uuid}",
            data={},
            headers={"x-test-subject": "alice", **JSON_HEADERS},
        )

    assert response.status_code == 403
    assert response.json()["error_code"] == "forbidden"
    assert slice_.container.directory.changes == []
    assert len(await slice_.store.uses(link.uuid)) == 0


async def test_the_refusal_without_script_is_a_page_with_its_own_sentence() -> None:
    slice_, link = await _window_slice()

    async with _client(slice_.web) as client:
        csrf = _csrf(await _page(client, link.uuid))
        response = await client.post(
            f"{DELEGATED_PREFIX}/{link.uuid}",
            data={"csrf_token": csrf},
            headers={"x-test-subject": "alice"},
        )

    assert response.status_code == 400
    assert response.headers["content-type"].startswith("text/html")
    assert "Tick the confirmation box before removing access." in response.text
    assert len(await slice_.store.uses(link.uuid)) == 0


async def test_a_confirmed_removal_answers_with_the_row_and_the_new_list() -> None:
    slice_, link = await _window_slice()

    async with _client(slice_.web) as client:
        csrf = _csrf(await _page(client, link.uuid))
        response = await client.post(
            f"{DELEGATED_PREFIX}/{link.uuid}",
            data={"csrf_token": csrf, "confirm": "yes"},
            headers={"x-test-subject": "alice", **JSON_HEADERS},
        )
        after = await _page(client, link.uuid)

    assert response.status_code == 200, response.text
    answer = response.json()
    assert answer["state"] == "completed"
    assert answer["row"] == {
        "operation": "unregister",
        "repository": "alice/one",
        "registered": False,
        "changed": True,
    }
    # The list the script draws from is the caller's list after the operation.
    assert answer["repositories"] == []
    assert len(await slice_.store.uses(link.uuid)) == 1
    # And the page a re-read renders agrees with it.
    assert 'data-repo-name="alice/one"' not in after
    assert "data-repo-empty>" in after


async def test_a_registration_answers_with_the_grown_list() -> None:
    slice_, link = await _window_slice(operation="register", repository="alice/two")

    async with _client(slice_.web) as client:
        csrf = _csrf(await _page(client, link.uuid))
        response = await client.post(
            f"{DELEGATED_PREFIX}/{link.uuid}",
            data={"csrf_token": csrf},
            headers={"x-test-subject": "alice", **JSON_HEADERS},
        )

    assert response.status_code == 200, response.text
    answer = response.json()
    assert answer["row"]["operation"] == "register"
    assert answer["row"]["registered"] is True
    assert answer["repositories"] == ["alice/one", "alice/two"]


async def test_the_one_time_answer_carries_no_repository_list() -> None:
    slice_ = _Slice()
    link = await slice_.open()

    async with _client(slice_.web) as client:
        csrf = _csrf(await _page(client, link.uuid))
        response = await client.post(
            f"{DELEGATED_PREFIX}/{link.uuid}",
            data={"csrf_token": csrf, "token": NEW_TOKEN},
            headers={"x-test-subject": "alice", **JSON_HEADERS},
        )

    assert response.status_code == 200, response.text
    answer = response.json()
    # The reusable page's redraw keys belong to the window; a spent link has
    # nothing to redraw.
    assert "repositories" not in answer
    assert "row" not in answer
