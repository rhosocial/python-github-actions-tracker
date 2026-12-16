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
from rhosocial.agentplane.errors import ValidationError
from rhosocial.agentplane.security.delegated.base import (
    EXACTLY_ONE,
    ReasonCode,
    ReasonPolicy,
    UsageEntry,
)

from rhosocial.github_actions_tracker.controllers.delegated import (
    DatabaseDelegatedLinkStore,
)

BASE_URL = "https://web.example"
PURPOSE = "rotate-credential"
BOUND_PURPOSE = "manage-repositories"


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
        UsageEntry(purpose=PURPOSE, ttl_seconds=300, target="credential.update"),
        UsageEntry(
            purpose=BOUND_PURPOSE,
            ttl_seconds=300,
            target="repo.manage",
            param_mapping={"user": "user"},
            subject_binding=True,
        ),
    )


async def test_a_link_issued_by_one_store_is_redeemed_by_another(bound) -> None:
    """The cross-process property: issue here, redeem there."""
    issuer = _store(*_usages())
    redeemer = _store(*_usages())

    link = await issuer.issue(purpose=PURPOSE, subject="alice", repository="acme/demo")

    assert link.url == f"{BASE_URL}/auth/delegated/{link.uuid}"
    delegation = await redeemer.check(link.uuid, subject="alice")
    assert delegation is not None
    assert delegation.purpose == PURPOSE
    assert delegation.fields == {"repository": "acme/demo"}
    assert delegation.subject == "alice"

    redeemed = await redeemer.redeem(link.uuid, subject="alice")
    assert redeemed is not None
    assert redeemed.uuid == link.uuid


async def test_redeem_is_single_use_even_between_instances(bound) -> None:
    """Only one redemption wins; the loser gets the same answer as unknown."""
    first = _store(*_usages())
    second = _store(*_usages())
    link = await first.issue(purpose=PURPOSE, subject="alice")

    won = await first.redeem(link.uuid, subject="alice")
    lost = await second.redeem(link.uuid, subject="alice")

    assert won is not None
    assert lost is None
    assert await first.state(link.uuid) == "redeemed"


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
    assert await store.redeem(link.uuid, subject="alice") is None
    assert await store.state(link.uuid) == "expired"


async def test_subject_binding_refuses_another_person(bound) -> None:
    """A bound link is only redeemable by the subject it was issued to."""
    store = _store(*_usages())
    link = await store.issue(purpose=BOUND_PURPOSE, subject="alice")

    assert await store.check(link.uuid, subject="bob") is None
    assert await store.redeem(link.uuid, subject="bob") is None
    # The refusal must not consume the link.
    assert await store.redeem(link.uuid, subject="alice") is not None


async def test_an_unbound_link_needs_no_subject(bound) -> None:
    """Without subject_binding, redemption does not require an identity."""
    store = _store(*_usages())
    link = await store.issue(purpose=PURPOSE, subject=None)

    redeemed = await store.redeem(link.uuid)
    assert redeemed is not None


async def test_unregistered_purpose_is_refused(bound) -> None:
    """A store only issues the purposes it registered -- the URL is not a secret."""
    store = _store(*_usages())
    with pytest.raises(ValueError, match="unregistered purpose"):
        await store.issue(purpose="not-registered", subject="alice")


async def test_unknown_token_answers_none(bound) -> None:
    """A made-up token behaves like an expired one: no existence oracle."""
    store = _store(*_usages())
    assert await store.check("0" * 32) is None
    assert await store.redeem("0" * 32) is None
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

    link = await issuer.issue(
        purpose=REASONED_PURPOSE, reason_codes=["repository_not_registered"]
    )
    delegation = await redeemer.check(link.uuid)

    assert delegation is not None
    assert delegation.reasons is not None
    assert delegation.reasons.codes == ("repository_not_registered",)
    assert delegation.reasons.version == 7
    assert delegation.reasons.label("en") == (
        ("repository_not_registered", "Not registered yet"),
    )
    assert delegation.reasons.label("zh_CN") == (("repository_not_registered", "????"),)


async def test_an_unknown_reason_is_refused_before_a_row_exists(bound) -> None:
    """Validation happens before the insert, not after it."""
    from rhosocial.github_actions_tracker.models import AsyncDelegatedLinkRecord

    store = _store(_reasoned_usage())
    before = await AsyncDelegatedLinkRecord.query().count()

    with pytest.raises(ValidationError):
        await store.issue(purpose=REASONED_PURPOSE, reason_codes=["because I said so"])

    assert await AsyncDelegatedLinkRecord.query().count() == before
