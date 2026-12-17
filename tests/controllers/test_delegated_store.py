# tests/controllers/test_delegated_store.py
"""The persisted delegated-link store, tested across two store instances.

The point of the table is that the process that issues a link and the process
that redeems it are different, so every test builds a *second* store over the
same bound database and makes the second one answer about the first one's rows.
An in-memory store would pass a single-instance test and fail in production.

The database is the real PostgreSQL the ``bound`` fixture provides; no fake
backend is involved, so the JSONB round trip and the conditional UPDATE are
tested as written.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from rhosocial.agentplane.errors import StateConflict, ValidationError
from rhosocial.agentplane.security.delegated.base import (
    EXACTLY_ONE,
    MODE_SESSION_WINDOW,
    USE_COMPLETED,
    USE_EXHAUSTED,
    USE_EXPIRED,
    USE_REVOKED,
    USE_SUBJECT_MISMATCH,
    ReasonCode,
    ReasonPolicy,
    UsageEntry,
    params_digest,
)

from rhosocial.github_actions_tracker.controllers.delegated import (
    DatabaseDelegatedLinkStore,
)

BASE_URL = "https://web.example"
PURPOSE = "rotate-credential"
BOUND_PURPOSE = "manage-repositories"
WINDOW_PURPOSE = "register-repositories"


def _store(*usages: UsageEntry) -> DatabaseDelegatedLinkStore:
    """One process's view of the shared table: no pool of its own.

    The models are bound by the ``bound`` fixture, so ``connection()`` yields
    nothing and the statements run on that binding -- exactly what two app
    processes sharing one database would see, without the pool.
    """
    return DatabaseDelegatedLinkStore(
        base_url=BASE_URL,
        endpoint="/auth/delegated",
        usages=usages,
    )


def _usages() -> tuple[UsageEntry, UsageEntry]:
    return (
        UsageEntry(
            purpose=PURPOSE,
            ttl_seconds=300,
            target="credential.update",
            subject_binding=False,
        ),
        UsageEntry(
            purpose=BOUND_PURPOSE,
            ttl_seconds=300,
            target="repo.manage",
            param_mapping={"user": "user"},
            subject_binding=True,
        ),
        UsageEntry(
            purpose=WINDOW_PURPOSE,
            ttl_seconds=300,
            target="repo.manage",
            param_mapping={"user": "user"},
            mode=MODE_SESSION_WINDOW,
            max_uses=2,
        ),
    )


async def test_a_link_issued_by_one_store_is_decided_by_another(bound) -> None:
    """The cross-process property: issue here, decide and execute there."""
    issuer = _store(*_usages())
    decider = _store(*_usages())

    link = await issuer.issue(purpose=PURPOSE, subject="alice", repository="acme/demo")

    assert link.url == f"{BASE_URL}/auth/delegated/{link.uuid}"
    delegation = await decider.check(link.uuid, subject="alice")
    assert delegation is not None
    assert delegation.purpose == PURPOSE
    assert delegation.fields == {"repository": "acme/demo"}
    assert delegation.subject == "alice"

    decided = await decider.decide(link.uuid, decision="approve", subject="alice")
    assert decided is not None and decided.state == "approved"
    executed = await decider.execute(link.uuid, subject="alice")
    assert executed is not None and executed.executions == 1


async def test_a_decision_is_single_use_even_between_instances(bound) -> None:
    """Only one decider wins; the loser sees a state conflict."""
    first = _store(*_usages())
    second = _store(*_usages())
    link = await first.issue(purpose=PURPOSE, subject="alice")

    won = await first.decide(link.uuid, decision="approve", subject="alice")
    with pytest.raises(StateConflict):
        await second.decide(link.uuid, decision="deny", subject="alice")

    assert won is not None
    assert await first.state(link.uuid) == "approved"


async def test_expired_link_is_unusable_and_reported_expired(bound) -> None:
    """Expiry is derived on read; a pending row past its time is ``expired``."""
    store = _store(*_usages())
    link = await store.issue(purpose=PURPOSE, ttl_seconds=1, subject="alice")
    # Move the row into the past instead of sleeping one second per test.
    record = await _record(link.uuid)
    assert record is not None
    record.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await record.save()

    assert await store.check(link.uuid, subject="alice") is None
    assert await store.decide(link.uuid, decision="approve", subject="alice") is None
    assert await store.state(link.uuid) == "expired"


async def test_subject_binding_refuses_another_person(bound) -> None:
    """A bound link is only decidable by the subject it was issued to."""
    store = _store(*_usages())
    link = await store.issue(purpose=BOUND_PURPOSE, subject="alice")

    assert await store.check(link.uuid, subject="bob") is None
    assert await store.decide(link.uuid, decision="approve", subject="bob") is None
    # The refusal must not consume the link.
    assert await store.decide(link.uuid, decision="approve", subject="alice") is not None


async def test_an_unbound_link_needs_no_subject(bound) -> None:
    """Without subject_binding, a decision does not require an identity."""
    store = _store(*_usages())
    link = await store.issue(purpose=PURPOSE, subject=None)

    decided = await store.decide(link.uuid, decision="approve")
    assert decided is not None


async def test_unregistered_purpose_is_refused(bound) -> None:
    """A store only issues the purposes it registered -- the URL is not a secret."""
    store = _store(*_usages())
    with pytest.raises(ValueError, match="unregistered purpose"):
        await store.issue(purpose="not-registered", subject="alice")


async def test_unknown_token_answers_none(bound) -> None:
    """A made-up token behaves like an expired one: no existence oracle."""
    store = _store(*_usages())
    assert await store.check("0" * 32) is None
    assert await store.decide("0" * 32, decision="approve") is None
    assert await store.execute("0" * 32) is None
    assert await store.state("0" * 32) is None


async def _record(token: str):
    """The stored row behind a token, for tests that need to age it."""
    from rhosocial.github_actions_tracker.models import AsyncDelegatedLinkRecord

    return await AsyncDelegatedLinkRecord.find_one(AsyncDelegatedLinkRecord.c.token == token)


REASONED_PURPOSE = "why-reasoned"


def _reasoned_usage() -> UsageEntry:
    """One purpose with a two-code vocabulary at version 7."""
    return UsageEntry(
        purpose=REASONED_PURPOSE,
        target="repo.manage",
        subject_binding=False,
        reasons=ReasonPolicy(
            codes={
                "repository_not_registered": ReasonCode(
                    code="repository_not_registered",
                    labels={"en": "Not registered yet", "zh_CN": "????"},
                ),
                "access_change": ReasonCode(
                    code="access_change",
                    labels={"en": "Access needs to change"},
                    risk="consent",
                ),
            },
            cardinality=EXACTLY_ONE,
            version=7,
        ),
    )


async def test_the_reason_snapshot_crosses_processes(bound) -> None:
    """The redeeming process sees the codes and labels the issuer snapshotted."""
    usage = _reasoned_usage()
    issuer = _store(usage)
    redeemer = _store(usage)

    link = await issuer.issue(purpose=REASONED_PURPOSE, reason_codes=["repository_not_registered"])
    delegation = await redeemer.check(link.uuid)

    assert delegation is not None
    assert delegation.reasons is not None
    assert delegation.reasons.codes == ("repository_not_registered",)
    assert delegation.reasons.version == 7
    assert delegation.reasons.label("en") == (("repository_not_registered", "Not registered yet"),)
    assert delegation.reasons.label("zh_CN") == (("repository_not_registered", "????"),)


async def test_an_unknown_reason_is_refused_before_a_row_exists(bound) -> None:
    """Validation happens before the insert, not after it."""
    from rhosocial.github_actions_tracker.models import AsyncDelegatedLinkRecord

    store = _store(_reasoned_usage())
    before = await AsyncDelegatedLinkRecord.query().count()

    with pytest.raises(ValidationError):
        await store.issue(purpose=REASONED_PURPOSE, reason_codes=["because I said so"])

    assert await AsyncDelegatedLinkRecord.query().count() == before


RESULT_PURPOSE = "manage-with-result"


def _result_usage() -> UsageEntry:
    """A subject-bound purpose that returns a one-time payload."""
    return UsageEntry(
        purpose=RESULT_PURPOSE,
        ttl_seconds=300,
        target="repo.manage",
        param_mapping={"user": "user"},
        subject_binding=True,
        result_mode="payload",
        result_ttl_seconds=30,
        grant_ttl_seconds=60,
        max_executions=1,
    )


async def test_a_decision_is_single_and_opens_a_grant(bound) -> None:
    store = _store(*_usages())
    link = await store.issue(purpose=BOUND_PURPOSE, subject="alice", repository="acme/demo")

    outcome = await store.decide(link.uuid, decision="approve", subject="alice")
    assert outcome is not None
    assert outcome.state == "approved"
    assert outcome.grant_expires_at is not None

    status = await store.status(link.uuid, requester="alice")
    assert status is not None and status.state == "approved"

    with pytest.raises(StateConflict):
        await store.decide(link.uuid, decision="deny", subject="alice")


async def test_execution_needs_an_approval_and_happens_once(bound) -> None:
    store = _store(*_usages())
    link = await store.issue(purpose=BOUND_PURPOSE, subject="alice", repository="acme/demo")

    with pytest.raises(StateConflict):
        await store.execute(link.uuid, subject="alice")

    await store.decide(link.uuid, decision="approve", subject="alice")
    first = await store.execute(link.uuid, subject="alice")
    assert first is not None and first.executions == 1

    with pytest.raises(StateConflict):
        await store.execute(link.uuid, subject="alice")


async def test_a_closed_grant_window_blocks_execution(bound) -> None:
    usage = UsageEntry(
        purpose=BOUND_PURPOSE,
        target="repo.manage",
        subject_binding=True,
        grant_ttl_seconds=1,
    )
    store = _store(usage)
    link = await store.issue(purpose=BOUND_PURPOSE, subject="alice", repository="acme/demo")
    await store.decide(link.uuid, decision="approve", subject="alice")

    record = await _record(link.uuid)
    assert record is not None
    record.grant_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await record.save()

    assert await store.execute(link.uuid, subject="alice") is None
    status = await store.status(link.uuid)
    assert status is not None and status.state == "expired"


async def test_finishing_holds_the_payload_for_one_read(bound) -> None:
    store = _store(_result_usage())
    link = await store.issue(purpose=RESULT_PURPOSE, subject="alice", repository="acme/demo")
    await store.decide(link.uuid, decision="approve", subject="alice")
    await store.execute(link.uuid, subject="alice")

    finished = await store.finish(link.uuid, ok=True, result={"repos": ["acme/demo"]})

    assert finished is not None
    assert finished.state == "completed"
    assert finished.result_available is True
    assert await store.view_result(link.uuid, subject="alice") == {"repos": ["acme/demo"]}
    assert await store.view_result(link.uuid, subject="alice") is None


async def test_a_failed_execution_is_terminal(bound) -> None:
    store = _store(_result_usage())
    link = await store.issue(purpose=RESULT_PURPOSE, subject="alice")
    await store.decide(link.uuid, decision="approve", subject="alice")
    await store.execute(link.uuid, subject="alice")

    finished = await store.finish(
        link.uuid,
        ok=False,
        error_code="github_timeout",
        error_message="GitHub did not answer in time",
    )

    assert finished is not None
    assert finished.state == "failed"
    assert finished.error_code == "github_timeout"
    assert finished.error_message == "GitHub did not answer in time"
    record = await _record(link.uuid)
    assert record is not None and record.error_code == "github_timeout"
    assert record.error_message == "GitHub did not answer in time"


async def test_the_trail_records_each_winning_transition(bound) -> None:
    store = _store(_result_usage())
    link = await store.issue(purpose=RESULT_PURPOSE, subject="alice")
    await store.decide(link.uuid, decision="approve", subject="alice")
    await store.execute(link.uuid, subject="alice")
    await store.finish(link.uuid, ok=True, result={"ok": True})

    assert [event.event for event in await store.events(link.uuid)] == [
        "created",
        "decided",
        "executed",
        "completed",
    ]


async def test_the_elicitation_delivery_and_its_notification_are_one_per_link(bound) -> None:
    """Which conversation saw the link is stored, and the notification is claimed once.

    Both sides are separate store instances, because the process that shows the
    link and the process that waits for the outcome need not be the same one.
    """
    issuer = _store(*_usages())
    claimer = _store(*_usages())
    link = await issuer.issue(purpose=PURPOSE, subject="alice")

    # Never delivered: nobody is owed a notification.
    assert await claimer.claim_elicitation_completion(link.uuid, session="conversation-1") is False

    await issuer.record_elicitation(link.uuid, session="conversation-1")
    # A second delivery cannot redirect the notification somewhere else.
    await issuer.record_elicitation(link.uuid, session="conversation-2")

    assert await claimer.claim_elicitation_completion(link.uuid, session="conversation-2") is False
    assert await claimer.claim_elicitation_completion(link.uuid, session="conversation-1") is True
    # Claimed means sent: another read finds nothing left to send.
    assert await claimer.claim_elicitation_completion(link.uuid, session="conversation-1") is False

    record = await _record(link.uuid)
    assert record is not None
    assert record.elicitation_session == "conversation-1"
    assert record.elicitation_notified_at is not None


async def test_an_unknown_token_records_and_claims_nothing(bound) -> None:
    store = _store(*_usages())

    await store.record_elicitation("nope", session="conversation-1")

    assert await store.claim_elicitation_completion("nope", session="conversation-1") is False


async def test_a_window_link_records_its_mode_and_budget(bound) -> None:
    store = _store(*_usages())
    link = await store.issue(purpose=WINDOW_PURPOSE, subject="alice")

    record = await _record(link.uuid)
    assert record is not None
    assert record.mode == MODE_SESSION_WINDOW
    assert record.max_uses == 2
    assert record.uses == 0


async def test_window_claims_are_shared_and_budgeted(bound) -> None:
    issuer = _store(*_usages())
    redeemer = _store(*_usages())
    link = await issuer.issue(purpose=WINDOW_PURPOSE, subject="alice")

    first = await redeemer.claim_use(
        link.uuid,
        subject="alice",
        action="register",
        params_digest=params_digest({"repo": "a/b"}),
    )
    second = await issuer.claim_use(
        link.uuid,
        subject="alice",
        action="register",
        params_digest=params_digest({"repo": "c/d"}),
    )
    third = await issuer.claim_use(
        link.uuid,
        subject="alice",
        action="register",
        params_digest=params_digest({"repo": "e/f"}),
    )

    assert first.allowed is True and first.remaining == 1
    assert second.allowed is True and second.remaining == 0
    assert third.allowed is False and third.reason == USE_EXHAUSTED


async def test_a_window_link_refuses_another_subject(bound) -> None:
    store = _store(*_usages())
    link = await store.issue(purpose=WINDOW_PURPOSE, subject="alice")

    claim = await store.claim_use(
        link.uuid,
        subject="bob",
        action="register",
        params_digest=params_digest({}),
    )

    assert claim.allowed is False
    assert claim.reason == USE_SUBJECT_MISMATCH


async def test_an_expired_window_blocks_the_claim(bound) -> None:
    store = _store(*_usages())
    link = await store.issue(purpose=WINDOW_PURPOSE, subject="alice")
    record = await _record(link.uuid)
    assert record is not None
    record.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await record.save()

    claim = await store.claim_use(
        link.uuid,
        subject="alice",
        action="register",
        params_digest=params_digest({}),
    )

    assert claim.allowed is False
    assert claim.reason == USE_EXPIRED


async def test_revoking_blocks_claims_and_decisions(bound) -> None:
    store = _store(*_usages())
    window = await store.issue(purpose=WINDOW_PURPOSE, subject="alice")
    once = await store.issue(purpose=PURPOSE, subject="alice")

    assert await store.revoke(window.uuid) is True
    assert await store.revoke(window.uuid) is False
    claim = await store.claim_use(
        window.uuid,
        subject="alice",
        action="register",
        params_digest=params_digest({}),
    )
    assert claim.allowed is False and claim.reason == USE_REVOKED

    assert await store.revoke(once.uuid) is True
    assert await store.decide(once.uuid, decision="approve", subject="alice") is None


async def test_a_use_records_its_outcome(bound) -> None:
    issuer = _store(*_usages())
    reader = _store(*_usages())
    link = await issuer.issue(purpose=WINDOW_PURPOSE, subject="alice")

    claim = await issuer.claim_use(
        link.uuid,
        subject="alice",
        action="register",
        params_digest=params_digest({"repo": "a/b"}),
    )
    assert claim.allowed and claim.use_id is not None
    await issuer.record_use(
        link.uuid,
        claim.use_id,
        state=USE_COMPLETED,
    )

    uses = await reader.uses(link.uuid)
    assert len(uses) == 1
    assert uses[0].subject == "alice"
    assert uses[0].action == "register"
    assert uses[0].state == USE_COMPLETED
    assert uses[0].params_digest == params_digest({"repo": "a/b"})
    assert uses[0].finished_at is not None


async def test_a_window_link_is_not_decidable(bound) -> None:
    store = _store(*_usages())
    link = await store.issue(purpose=WINDOW_PURPOSE, subject="alice")

    with pytest.raises(StateConflict):
        await store.decide(link.uuid, decision="approve", subject="alice")


async def test_a_started_use_can_be_failed_when_stale(bound) -> None:
    store = _store(*_usages())
    link = await store.issue(purpose=WINDOW_PURPOSE, subject="alice")
    claim = await store.claim_use(
        link.uuid,
        subject="alice",
        action="register",
        params_digest=params_digest({}),
    )
    assert claim.allowed

    affected = await store.fail_stale_uses(link.uuid, older_than_seconds=0)
    assert affected == 1

    uses = await store.uses(link.uuid)
    assert uses[0].state == "failed"
    assert uses[0].error_code == "stale"
