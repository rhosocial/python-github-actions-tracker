# tests/adapters/test_agentplane_delegated.py
"""The delegated-link use case: rotate a stored PAT without exposing it.

The MCP side only requests a link (uuid / url / expiry); the value is typed
into the FastAPI confirmation page, and the target action writes it. The tests
run the real store, the real pages and the real PostgreSQL-backed credential
controller, so "the link is redeemed" and "the credential changed" are read
back from their own storage rather than from the action's answer.
"""

from __future__ import annotations

import json
import logging
import re
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from conftest import make_token_service
from pydantic import SecretStr
from rhosocial.agentplane import (
    ActionContext,
    DelegatedIssueInput,
    DelegatedPurposesInput,
    DelegatedStateInput,
    DelegatedWaitInput,
    ElicitationUnavailable,
    PermissionDenied,
    Principal,
)
from rhosocial.agentplane.application.async_ import AsyncApplication, AsyncMountedAction
from rhosocial.agentplane.core.container.async_ import AsyncContainer
from rhosocial.agentplane.errors import ValidationError
from rhosocial.agentplane.surfaces.async_ import abare_surface

from rhosocial.github_actions_tracker.adapters.mcp.scopes import CREDENTIAL_SCOPE
from rhosocial.github_actions_tracker.adapters.web.session import WebSessionIdentity
from rhosocial.github_actions_tracker.agentplane_app import (
    DELEGATED_PREFIX,
    DELEGATED_PURPOSES,
    UPDATE_PAT_PURPOSE,
    UpdatePat,
    UpdatePatInput,
    build_delegated_store,
    build_delegated_web_app,
    delegated_link_specs,
    no_step_up,
)
from rhosocial.github_actions_tracker.controllers.directory import UserDirectoryController
from rhosocial.github_actions_tracker.models import (
    AsyncDelegatedLinkRecord,
    AsyncGhatUser,
    AsyncPatCredential,
)

ISSUER = "https://auth.example/realms/main"
CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')
OLD_TOKEN = "ghp_old_alice"
NEW_TOKEN = "ghp_new_alice"


# --- helpers ------------------------------------------------------------------


def _principal(subject: str) -> Principal:
    """A verified person: both identity halves, like an OAuth token."""
    return Principal(
        subject,
        frozenset({CREDENTIAL_SCOPE}),
        claims={"iss": ISSUER, "sub": subject},
    )


class _HeaderIdentity:
    """Test browser login: ``X-Test-Subject`` names the person."""

    async def __call__(self, request: Any) -> Principal | None:
        subject = request.headers.get("x-test-subject")
        return _principal(subject) if subject else None


def _slice(step_up: Any = no_step_up) -> SimpleNamespace:
    """One wired slice: store, MCP application, web application, container."""
    store = build_delegated_store(base_url="https://web.example")
    container = SimpleNamespace(
        token=make_token_service(),
        directory=UserDirectoryController(),
    )
    web = build_delegated_web_app(
        container,
        store=store,
        step_up=step_up,
        identity_resolver=_HeaderIdentity(),
    )
    mcp = AsyncApplication(
        title="delegated-links",
        settings=None,
        container=AsyncContainer(),
        actions=tuple(
            AsyncMountedAction(spec=spec, surface="mcp") for spec in delegated_link_specs(store)
        ),
        surfaces={"mcp": abare_surface("mcp")},
    )
    return SimpleNamespace(store=store, container=container, web=web, mcp=mcp)


async def _seed() -> tuple[AsyncGhatUser, AsyncGhatUser]:
    """Two people, each with one stored PAT; returns (alice, bob)."""
    directory = UserDirectoryController()
    alice = await directory.resolve(ISSUER, "alice")
    bob = await directory.resolve(ISSUER, "bob")
    await AsyncPatCredential(name="alice-pat", token=OLD_TOKEN, user_id=alice.id).save()
    await AsyncPatCredential(name="bob-pat", token="ghp_old_bob", user_id=bob.id).save()
    return alice, bob


async def _issue(
    mcp: AsyncApplication,
    *,
    subject: str = "alice",
    credential_name: str = "alice-pat",
    reason_codes: list[str] | None = None,
    fields: dict[str, Any] | None = None,
    transport: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Issue a link through the MCP request action, as ``subject``."""
    raw = {
        "purpose": UPDATE_PAT_PURPOSE,
        "credential_name": credential_name,
        "reason_codes": reason_codes or ["pat_expired"],
    }
    raw.update(fields or {})
    ctx = ActionContext(
        identity=_principal(subject),
        input=DelegatedIssueInput.from_protocol_data(raw),
        transport=dict(transport or {}),
    )
    return await mcp.dispatch("delegated.request", ctx)


async def _wait(slice_: Any, token: str, elicitation: Any) -> dict[str, Any]:
    """Run ``delegated_wait`` as ``alice`` in the conversation behind *elicitation*."""
    return await slice_.mcp.dispatch(
        "delegated.wait",
        ActionContext(
            identity=_principal("alice"),
            input=DelegatedWaitInput(token, 5),
            transport={"elicitation": elicitation},
        ),
    )


def _client(web: Any, cookies: dict[str, str] | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=web),
        base_url="http://test",
        cookies=cookies,
    )


def _csrf(html: str) -> str:
    match = CSRF_RE.search(html)
    assert match is not None
    return match.group(1)


async def _stored_token(name: str) -> str:
    row = await AsyncPatCredential.find_by_name(name)
    assert row is not None
    return row.token


# --- the registered purpose ---------------------------------------------------


def test_add_pat_is_the_registered_subject_bound_purpose() -> None:
    usage = DELEGATED_PURPOSES["add_pat"]
    assert usage.ttl_seconds == 300
    assert usage.target == "pat.add"
    assert usage.param_mapping == {"user": "user", "name": "credential_name"}
    assert usage.subject_binding is True
    assert usage.reasons is not None
    assert set(usage.reasons.codes) == {"pat_missing", "scope_updated", "pat_expired"}
    assert usage.reasons.cardinality == "exactly_one"


def test_update_pat_is_the_registered_subject_bound_purpose() -> None:
    usage = DELEGATED_PURPOSES["update_pat"]
    assert usage.ttl_seconds == 300
    assert usage.target == "pat.update"
    assert usage.param_mapping == {"user": "user", "name": "credential_name"}
    assert usage.subject_binding is True
    assert usage.reasons is not None
    assert set(usage.reasons.codes) == {"pat_expired", "pat_compromised", "scope_changed"}
    assert usage.reasons.cardinality == "exactly_one"
    assert usage.reasons.version == 1


async def test_the_page_shows_the_service_label_not_model_text(bound) -> None:
    """The confirmation page displays the deployment's label for the code."""
    await _seed()
    slice_ = _slice()
    link = await _issue(slice_.mcp, reason_codes=["pat_compromised"])

    async with _client(slice_.web) as client:
        view = await client.get(
            f"{DELEGATED_PREFIX}/{link['uuid']}",
            headers={"x-test-subject": "alice"},
        )

    assert view.status_code == 200, view.text
    assert "pat_compromised" in view.text
    assert "The token may have leaked" in view.text


async def test_a_reason_outside_the_vocabulary_issues_nothing(bound) -> None:
    """A model cannot write its own reason; the refusal happens before a row."""
    await _seed()
    slice_ = _slice()
    before = await AsyncDelegatedLinkRecord.query().count()

    with pytest.raises(ValidationError) as caught:
        await _issue(slice_.mcp, reason_codes=["because the model said so"])

    assert caught.value.details["code"] == "delegation.reason_unknown"
    assert await AsyncDelegatedLinkRecord.query().count() == before


# --- the happy path -----------------------------------------------------------


async def test_a_redeems_the_link_and_the_credential_changes(bound) -> None:
    await _seed()
    slice_ = _slice()
    link = await _issue(slice_.mcp)
    # The MCP channel sees only the public projection.
    assert set(link) >= {"uuid", "url", "expires_at", "display_origin", "purpose_label"}

    async with _client(slice_.web) as client:
        view = await client.get(
            f"{DELEGATED_PREFIX}/{link['uuid']}",
            headers={"x-test-subject": "alice"},
        )
        assert view.status_code == 200, view.text
        csrf = _csrf(view.text)

        submit = await client.post(
            f"{DELEGATED_PREFIX}/{link['uuid']}",
            data={"csrf_token": csrf, "token": NEW_TOKEN},
            headers={"x-test-subject": "alice"},
        )
        assert submit.status_code == 200, submit.text
        # The value went browser -> action -> credential row, never back out.
        assert NEW_TOKEN not in submit.text
        assert await _stored_token("alice-pat") == NEW_TOKEN
        assert await slice_.store.state(link["uuid"]) == "completed"

        # One-time: the same link answers with the state it reached, and the
        # credential is not touched again -- the page is not sent back to a
        # consumed URL to read "this link has expired".
        second = await client.post(
            f"{DELEGATED_PREFIX}/{link['uuid']}",
            data={"csrf_token": csrf, "token": "ghp_again"},
            headers={"x-test-subject": "alice"},
        )
        assert second.status_code == 200, second.text
        assert "Action completed" in second.text
        assert await _stored_token("alice-pat") == NEW_TOKEN
        assert await slice_.store.state(link["uuid"]) == "completed"


async def test_the_link_is_bound_to_the_caller_not_to_model_fields(bound) -> None:
    """A model-supplied ``subject`` is dropped: the link stays alice's."""
    await _seed()
    slice_ = _slice()
    link = await _issue(slice_.mcp, fields={"subject": "bob"})

    async with _client(slice_.web) as client:
        view = await client.get(
            f"{DELEGATED_PREFIX}/{link['uuid']}",
            headers={"x-test-subject": "alice"},
        )
        assert view.status_code == 200, view.text
        submit = await client.post(
            f"{DELEGATED_PREFIX}/{link['uuid']}",
            data={"csrf_token": _csrf(view.text), "token": NEW_TOKEN},
            headers={"x-test-subject": "alice"},
        )
        assert submit.status_code == 200, submit.text
    assert await _stored_token("alice-pat") == NEW_TOKEN


# --- who may decide -----------------------------------------------------------
async def test_b_cannot_redeem_a_link_issued_to_a(bound) -> None:
    await _seed()
    slice_ = _slice()
    link = await _issue(slice_.mcp)

    async with _client(slice_.web) as client:
        view = await client.get(
            f"{DELEGATED_PREFIX}/{link['uuid']}",
            headers={"x-test-subject": "alice"},
        )
        response = await client.post(
            f"{DELEGATED_PREFIX}/{link['uuid']}",
            data={"csrf_token": _csrf(view.text), "token": "ghp_bob_attempt"},
            headers={"x-test-subject": "bob"},
        )

    assert response.status_code == 410
    assert await _stored_token("alice-pat") == OLD_TOKEN
    assert await slice_.store.state(link["uuid"]) == "pending"


async def test_the_target_refuses_another_users_credential(bound) -> None:
    """Defense in depth: even a direct call cannot rotate someone else's PAT."""
    await _seed()
    slice_ = _slice()
    ctx = ActionContext(
        identity=_principal("alice"),
        input=UpdatePatInput(
            user="alice",
            name="bob-pat",
            token=SecretStr("ghp_stolen"),
        ),
    )

    with pytest.raises(PermissionDenied):
        await UpdatePat(slice_.container).run(ctx)

    assert await _stored_token("bob-pat") == "ghp_old_bob"


# --- step-up ------------------------------------------------------------------


async def test_step_up_refusal_is_403_and_does_not_redeem(bound) -> None:
    await _seed()
    attempts: list[int] = []

    async def step_up(ctx: ActionContext) -> None:
        attempts.append(1)
        if len(attempts) == 1:
            raise PermissionDenied("stronger authentication required")

    slice_ = _slice(step_up=step_up)
    link = await _issue(slice_.mcp)

    async with _client(slice_.web) as client:
        view = await client.get(
            f"{DELEGATED_PREFIX}/{link['uuid']}",
            headers={"x-test-subject": "alice"},
        )
        csrf = _csrf(view.text)

        refused = await client.post(
            f"{DELEGATED_PREFIX}/{link['uuid']}",
            data={"csrf_token": csrf, "token": NEW_TOKEN},
            headers={"x-test-subject": "alice"},
        )
        assert refused.status_code == 403
        assert await slice_.store.state(link["uuid"]) == "pending"
        assert await _stored_token("alice-pat") == OLD_TOKEN

        accepted = await client.post(
            f"{DELEGATED_PREFIX}/{link['uuid']}",
            data={"csrf_token": csrf, "token": NEW_TOKEN},
            headers={"x-test-subject": "alice"},
        )
        assert accepted.status_code == 200, accepted.text

    assert len(attempts) == 2
    assert await slice_.store.state(link["uuid"]) == "completed"
    assert await _stored_token("alice-pat") == NEW_TOKEN


# --- secrecy ------------------------------------------------------------------


async def test_the_new_value_never_reaches_the_logs(bound, caplog) -> None:
    await _seed()
    slice_ = _slice()
    link = await _issue(slice_.mcp)

    with caplog.at_level(logging.INFO):
        async with _client(slice_.web) as client:
            view = await client.get(
                f"{DELEGATED_PREFIX}/{link['uuid']}",
                headers={"x-test-subject": "alice"},
            )
            response = await client.post(
                f"{DELEGATED_PREFIX}/{link['uuid']}",
                data={"csrf_token": _csrf(view.text), "token": NEW_TOKEN},
                headers={"x-test-subject": "alice"},
            )
    assert response.status_code == 200

    assert NEW_TOKEN not in caplog.text
    # The input model does not print it either, even if something logs the input.
    rendered = repr(UpdatePatInput(user="alice", name="alice-pat", token=SecretStr(NEW_TOKEN)))
    assert NEW_TOKEN not in rendered
    assert "token" not in rendered


# --- the browser session path ------------------------------------------------


class _SessionResolver:
    """The resolver the production adapter wraps; the test supplies the token."""

    async def resolve(self, credential: str | None):
        return _principal("alice") if credential == "session-token" else None


async def test_an_anonymous_browser_is_sent_to_the_login_page(bound) -> None:
    await _seed()
    slice_ = _slice()
    identity = WebSessionIdentity(_SessionResolver(), cookie_name="RHOSOCIAL_ACCESS")
    web = build_delegated_web_app(
        slice_.container,
        store=slice_.store,
        step_up=no_step_up,
        identity_resolver=identity,
        login_url="http://user-app.test/auth/continue",
    )

    async with _client(web) as client:
        response = await client.get(f"{DELEGATED_PREFIX}/anything")

    assert response.status_code == 303
    assert response.headers["location"].startswith("http://user-app.test/auth/continue?next=")
    assert "%2Fauth%2Fdelegated%2Fanything" in response.headers["location"]


async def test_a_session_cookie_reaches_the_delegated_page_and_redeems(bound) -> None:
    """Same flow as the header test, with ``WebSessionIdentity`` in front."""
    await _seed()
    slice_ = _slice()
    link = await _issue(slice_.mcp)
    identity = WebSessionIdentity(_SessionResolver(), cookie_name="RHOSOCIAL_ACCESS")
    web = build_delegated_web_app(
        slice_.container,
        store=slice_.store,
        step_up=no_step_up,
        identity_resolver=identity,
    )

    async with _client(web, cookies={"RHOSOCIAL_ACCESS": "session-token"}) as client:
        view = await client.get(f"{DELEGATED_PREFIX}/{link['uuid']}")
        assert view.status_code == 200, view.text
        submit = await client.post(
            f"{DELEGATED_PREFIX}/{link['uuid']}",
            data={"csrf_token": _csrf(view.text), "token": NEW_TOKEN},
        )

    assert submit.status_code == 200, submit.text
    assert await _stored_token("alice-pat") == NEW_TOKEN
    assert await slice_.store.state(link["uuid"]) == "completed"


async def test_the_purpose_catalogue_lists_this_service_vocabulary(bound) -> None:
    """The model reads the closed list at call time, in its own language."""
    slice_ = _slice()
    ctx = ActionContext(
        identity=_principal("alice"),
        input=DelegatedPurposesInput(locale="zh_CN"),
    )

    result = await slice_.mcp.dispatch("delegated.purposes", ctx)

    by_purpose = {entry["purpose"]: entry for entry in result["purposes"]}
    assert {code["code"] for code in by_purpose["update_pat"]["reasons"]} == {
        "pat_expired",
        "pat_compromised",
        "scope_changed",
    }
    labels = {code["code"]: code["label"] for code in by_purpose["update_pat"]["reasons"]}
    assert labels["pat_compromised"] == "令牌可能已泄露"
    assert by_purpose["add_pat"]["reason_cardinality"] == "exactly_one"
    assert by_purpose["manage_repos"]["reason_cardinality"] == "one_or_more"


def test_every_reason_carries_all_six_interface_languages() -> None:
    """A missing label would silently show English on that language's page."""
    for usage in DELEGATED_PURPOSES.values():
        assert usage.reasons is not None
        for reason in usage.reasons.codes.values():
            assert set(reason.labels) == {"en", "zh_CN", "ar", "fr", "ru", "es"}
            assert all(reason.labels.values())


async def test_the_catalogue_resolves_labels_per_language(bound) -> None:
    slice_ = _slice()
    expected = {
        "fr": "Le jeton a peut-être fuité",
        "es": "Es posible que el token se haya filtrado",
        "ru": "Возможна утечка токена",
        "ar": "قد يكون الرمز قد تسرَّب",
    }
    for locale, label in expected.items():
        result = await slice_.mcp.dispatch(
            "delegated.purposes",
            ActionContext(
                identity=_principal("alice"),
                input=DelegatedPurposesInput(locale=locale),
            ),
        )
        by_purpose = {entry["purpose"]: entry for entry in result["purposes"]}
        labels = {code["code"]: code["label"] for code in by_purpose["update_pat"]["reasons"]}
        assert labels["pat_compromised"] == label


class _FakeElicitation:
    """The host's URL-elicitation capability, as the MCP shell supplies it."""

    def __init__(
        self,
        *,
        action: Any = "accept",
        session: str = "conversation-1",
        supports: bool = True,
        failure: BaseException | None = None,
    ) -> None:
        self.supports_url = supports
        self.action = action
        self.session = session
        self.failure = failure
        self.calls: list[tuple[str, str, str]] = []
        self.completed: list[str] = []

    async def url(self, message: str, url: str, elicitation_id: str) -> Any:
        self.calls.append((message, url, elicitation_id))
        if self.failure is not None:
            raise self.failure
        return self.action

    async def complete(self, elicitation_id: str) -> None:
        self.completed.append(elicitation_id)


async def test_a_url_capable_client_is_asked_to_open_the_link(bound) -> None:
    """The host presents the URL; the link itself stays undecided."""
    await _seed()
    slice_ = _slice()
    elicitation = _FakeElicitation()

    link = await _issue(slice_.mcp, transport={"elicitation": elicitation})

    assert link["display_origin"].startswith("http")
    assert link["purpose_label"] == "Rotate a stored GitHub token"
    assert link["elicitation"] == {"action": "accept"}
    assert elicitation.calls and elicitation.calls[0][1] == link["url"]
    assert elicitation.calls[0][2] == link["uuid"]
    assert await slice_.store.state(link["uuid"]) == "pending"


async def test_a_client_without_url_elicitation_just_gets_the_link(bound) -> None:
    await _seed()
    slice_ = _slice()

    link = await _issue(slice_.mcp)

    assert "elicitation" not in link
    assert link["url"].startswith("http")


@pytest.mark.parametrize("action", ["accept", "decline", "cancel"])
async def test_no_action_approves_or_executes_anything(action: str) -> None:
    """accept/decline/cancel only say whether the person agreed to open the URL."""
    slice_ = _slice()
    elicitation = _FakeElicitation(action=action)

    link = await _issue(slice_.mcp, transport={"elicitation": elicitation})

    assert link["elicitation"] == {"action": action}
    status = await slice_.store.status(link["uuid"])
    assert status is not None
    assert status.state == "pending"
    assert status.decision is None
    assert status.executions == 0
    assert await slice_.store.state(link["uuid"]) == "pending"


async def test_a_declared_capability_without_a_back_channel_falls_back() -> None:
    """A stateless request advertises URL support and still cannot deliver it."""
    slice_ = _slice()
    elicitation = _FakeElicitation(supports=False)

    link = await _issue(slice_.mcp, transport={"elicitation": elicitation})

    assert "elicitation" not in link
    assert elicitation.calls == []
    assert await slice_.store.state(link["uuid"]) == "pending"


async def test_a_missing_action_is_not_treated_as_consent(caplog) -> None:
    slice_ = _slice()
    elicitation = _FakeElicitation(action=None)

    with caplog.at_level(logging.WARNING):
        link = await _issue(slice_.mcp, transport={"elicitation": elicitation})

    assert "elicitation" not in link
    assert link["url"].startswith("http")
    assert any(
        record.levelno == logging.WARNING and "elicitation" in record.message.lower()
        for record in caplog.records
    )
    assert await slice_.store.state(link["uuid"]) == "pending"


async def test_expected_unavailability_is_a_silent_fallback(caplog) -> None:
    slice_ = _slice()
    elicitation = _FakeElicitation(
        failure=ElicitationUnavailable("this transport has no back channel")
    )

    with caplog.at_level(logging.WARNING):
        link = await _issue(slice_.mcp, transport={"elicitation": elicitation})

    assert "elicitation" not in link
    assert not [
        record
        for record in caplog.records
        if record.levelno >= logging.WARNING and "elicitation" in record.message.lower()
    ]


async def test_an_unexpected_failure_warns_and_still_returns_the_link(caplog) -> None:
    slice_ = _slice()
    elicitation = _FakeElicitation(failure=RuntimeError("transport died"))

    with caplog.at_level(logging.WARNING):
        link = await _issue(slice_.mcp, transport={"elicitation": elicitation})

    assert "elicitation" not in link
    assert link["url"].startswith("http")
    assert any("URL elicitation failed" in record.message for record in caplog.records)
    assert await slice_.store.state(link["uuid"]) == "pending"


async def test_the_wait_tells_only_the_conversation_that_saw_the_link() -> None:
    """The notification follows the conversation that was asked, once."""
    slice_ = _slice()
    asked = _FakeElicitation(session="conversation-1")
    link = await _issue(slice_.mcp, transport={"elicitation": asked})
    await slice_.store.decide(link["uuid"], decision="approve", subject="alice")

    other = _FakeElicitation(session="conversation-2")
    first = await _wait(slice_, link["uuid"], other)

    assert first["status"] == "completed"
    assert first["data"] == {"uuid": link["uuid"]}
    assert other.completed == []

    second = await _wait(slice_, link["uuid"], asked)

    assert second == first
    assert asked.completed == [link["uuid"]]

    again = await _wait(slice_, link["uuid"], asked)

    assert again == first
    assert asked.completed == [link["uuid"]]


async def test_a_conversation_that_was_never_asked_is_not_told() -> None:
    slice_ = _slice()
    link = await _issue(slice_.mcp)
    await slice_.store.decide(link["uuid"], decision="deny", subject="alice")
    elicitation = _FakeElicitation()

    result = await _wait(slice_, link["uuid"], elicitation)

    assert result == {"status": "declined", "data": None}
    assert elicitation.completed == []


async def test_a_failed_link_keeps_its_reason_and_is_told_once() -> None:
    """The terminal vocabulary and the failure fields are unchanged."""
    slice_ = _slice()
    elicitation = _FakeElicitation(session="conversation-1")
    link = await _issue(slice_.mcp, transport={"elicitation": elicitation})
    await slice_.store.decide(link["uuid"], decision="approve", subject="alice")
    await slice_.store.execute(link["uuid"], subject="alice")
    await slice_.store.finish(
        link["uuid"],
        ok=False,
        error_code="forbidden",
        error_message="GitHub rejected the new token",
    )

    result = await _wait(slice_, link["uuid"], elicitation)

    assert result == {
        "status": "failed",
        "data": None,
        "error_code": "forbidden",
        "error_message": "GitHub rejected the new token",
    }
    assert elicitation.completed == [link["uuid"]]


async def test_the_status_tool_follows_the_link_without_waiting(bound) -> None:
    """A model can poll a decision and its grant instead of blocking on wait."""
    await _seed()
    slice_ = _slice()
    link = await _issue(slice_.mcp)
    ctx = ActionContext(
        identity=_principal("alice"),
        input=DelegatedStateInput(link["uuid"]),
    )

    pending = await slice_.mcp.dispatch("delegated.status", ctx)
    assert pending["state"] == "pending"
    assert pending["result_available"] is False

    await slice_.store.decide(link["uuid"], decision="approve", subject="alice")
    approved = await slice_.mcp.dispatch("delegated.status", ctx)

    assert approved["state"] == "approved"
    assert approved["decision"] == "approve"
    assert approved["grant_expires_at"] is not None
    assert approved["executions"] == 0


async def test_a_step_up_requirement_redirects_the_browser(bound) -> None:
    """The person is sent to re-authenticate, then back to this page."""
    from urllib.parse import quote

    from rhosocial.agentplane import ReauthenticationRequired

    async def step_up(ctx: ActionContext) -> None:
        raise ReauthenticationRequired(
            "fresh sign-in required",
            redirect_url="https://app.example/auth/step-up",
        )

    await _seed()
    slice_ = _slice(step_up=step_up)
    link = await _issue(slice_.mcp)

    async with _client(slice_.web) as client:
        view = await client.get(
            f"{DELEGATED_PREFIX}/{link['uuid']}",
            headers={"x-test-subject": "alice"},
        )
        response = await client.post(
            f"{DELEGATED_PREFIX}/{link['uuid']}",
            data={"csrf_token": _csrf(view.text)},
            headers={"x-test-subject": "alice"},
        )

    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("https://app.example/auth/step-up?next=")
    assert quote(f"{DELEGATED_PREFIX}/{link['uuid']}", safe="") in location
    assert await slice_.store.state(link["uuid"]) == "pending"


# --- the in-place answer (the page script's JSON) -----------------------------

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
JSON_HEADERS = {"Accept": "application/json"}


async def test_the_page_is_answered_json_and_a_resubmit_reads_the_state(bound) -> None:
    """Submitting twice is one decision, one execution and two reads."""
    await _seed()
    slice_ = _slice()
    link = await _issue(slice_.mcp)

    async with _client(slice_.web) as client:
        view = await client.get(
            f"{DELEGATED_PREFIX}/{link['uuid']}",
            headers={"x-test-subject": "alice"},
        )
        csrf = _csrf(view.text)
        submit = await client.post(
            f"{DELEGATED_PREFIX}/{link['uuid']}",
            data={"csrf_token": csrf, "token": NEW_TOKEN},
            headers={"x-test-subject": "alice", **JSON_HEADERS},
        )

        assert submit.status_code == 200, submit.text
        assert submit.headers["content-type"].startswith("application/json")
        answer = json.loads(submit.text)
        assert JSON_KEYS <= set(answer)
        assert answer["state"] == "completed"
        assert answer["decision"] == "approve"
        assert answer["purpose"] == UPDATE_PAT_PURPOSE
        assert answer["error_code"] is None
        assert answer["redirect"] is None
        # The new token went browser -> action -> row, never back out.
        assert NEW_TOKEN not in submit.text

        again = await client.post(
            f"{DELEGATED_PREFIX}/{link['uuid']}",
            data={"csrf_token": csrf, "token": "ghp_again"},
            headers={"x-test-subject": "alice", **JSON_HEADERS},
        )

    assert again.status_code == 200, again.text
    assert json.loads(again.text)["state"] == "completed"
    assert await _stored_token("alice-pat") == NEW_TOKEN
    assert await slice_.store.state(link["uuid"]) == "completed"


async def test_the_json_csrf_refusal_redeems_nothing(bound) -> None:
    await _seed()
    slice_ = _slice()
    link = await _issue(slice_.mcp)

    async with _client(slice_.web) as client:
        await client.get(
            f"{DELEGATED_PREFIX}/{link['uuid']}",
            headers={"x-test-subject": "alice"},
        )
        response = await client.post(
            f"{DELEGATED_PREFIX}/{link['uuid']}",
            data={"token": NEW_TOKEN},
            headers={"x-test-subject": "alice", **JSON_HEADERS},
        )

    assert response.status_code == 403
    answer = json.loads(response.text)
    assert answer["state"] == "failed"
    assert answer["error_code"] == "forbidden"
    assert answer["error_message"]
    assert await slice_.store.state(link["uuid"]) == "pending"
    assert await _stored_token("alice-pat") == OLD_TOKEN


async def test_the_json_answer_to_another_subject_is_a_410(bound) -> None:
    await _seed()
    slice_ = _slice()
    link = await _issue(slice_.mcp)

    async with _client(slice_.web) as client:
        view = await client.get(
            f"{DELEGATED_PREFIX}/{link['uuid']}",
            headers={"x-test-subject": "alice"},
        )
        response = await client.post(
            f"{DELEGATED_PREFIX}/{link['uuid']}",
            data={"csrf_token": _csrf(view.text), "token": "ghp_bob_attempt"},
            headers={"x-test-subject": "bob", **JSON_HEADERS},
        )

    assert response.status_code == 410
    assert json.loads(response.text)["state"] == "invalid"
    assert await _stored_token("alice-pat") == OLD_TOKEN
    assert await slice_.store.state(link["uuid"]) == "pending"


async def test_a_json_step_up_carries_the_redirect_instead_of_a_303(bound) -> None:
    """``fetch`` must not follow a 303: the page assigns the URL itself."""
    from urllib.parse import quote

    from rhosocial.agentplane import ReauthenticationRequired

    async def step_up(ctx: ActionContext) -> None:
        raise ReauthenticationRequired(
            "fresh sign-in required",
            redirect_url="https://app.example/auth/step-up",
        )

    await _seed()
    slice_ = _slice(step_up=step_up)
    link = await _issue(slice_.mcp)

    async with _client(slice_.web) as client:
        view = await client.get(
            f"{DELEGATED_PREFIX}/{link['uuid']}",
            headers={"x-test-subject": "alice"},
        )
        response = await client.post(
            f"{DELEGATED_PREFIX}/{link['uuid']}",
            data={"csrf_token": _csrf(view.text), "token": NEW_TOKEN},
            headers={"x-test-subject": "alice", **JSON_HEADERS},
        )

    assert response.status_code == 403
    answer = json.loads(response.text)
    assert answer["state"] == "failed"
    assert answer["error_code"] == "reauthentication_required"
    assert answer["redirect"].startswith("https://app.example/auth/step-up?next=")
    assert quote(f"{DELEGATED_PREFIX}/{link['uuid']}", safe="") in answer["redirect"]
    assert await slice_.store.state(link["uuid"]) == "pending"
    assert await _stored_token("alice-pat") == OLD_TOKEN


async def test_the_result_read_is_json_and_repeatable(bound) -> None:
    """No payload in this purpose: the read reports state, never a 410."""
    await _seed()
    slice_ = _slice()
    link = await _issue(slice_.mcp)

    async with _client(slice_.web) as client:
        view = await client.get(
            f"{DELEGATED_PREFIX}/{link['uuid']}",
            headers={"x-test-subject": "alice"},
        )
        submit = await client.post(
            f"{DELEGATED_PREFIX}/{link['uuid']}",
            data={"csrf_token": _csrf(view.text), "token": NEW_TOKEN},
            headers={"x-test-subject": "alice", **JSON_HEADERS},
        )
        assert submit.status_code == 200, submit.text

        first = await client.get(
            f"{DELEGATED_PREFIX}/{link['uuid']}/result",
            headers={"x-test-subject": "alice", **JSON_HEADERS},
        )
        second = await client.get(
            f"{DELEGATED_PREFIX}/{link['uuid']}/result",
            headers={"x-test-subject": "alice", **JSON_HEADERS},
        )

    assert first.status_code == 200
    first_answer = json.loads(first.text)
    assert first_answer["state"] == "completed"
    assert first_answer["note"] == "This purpose does not return a result."
    assert "result" not in first_answer
    assert second.status_code == 200
    assert json.loads(second.text)["state"] == "completed"
