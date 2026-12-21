# tests/adapters/test_step_up.py
"""Step-up is evidence from the verified token, not a page that says "yes"."""

from __future__ import annotations

import time

import pytest
from rhosocial.agentplane import ActionContext, PermissionDenied, Principal

from rhosocial.github_actions_tracker.agentplane_app import require_step_up
from rhosocial.github_actions_tracker.authorization.local_identity import ELEVATED_UNTIL_CLAIM


def _ctx(claims: dict) -> ActionContext:
    return ActionContext(
        identity=Principal(subject="alice", scopes=frozenset(), claims=dict(claims))
    )


async def test_a_recent_sign_in_passes() -> None:
    check = require_step_up(max_age_seconds=300, step_up_url="http://app/auth/step-up")
    await check(_ctx({"auth_time": int(time.time()) - 10}))


async def test_a_stale_sign_in_is_refused_with_the_step_up_url() -> None:
    check = require_step_up(max_age_seconds=60, step_up_url="http://app/auth/step-up")

    with pytest.raises(PermissionDenied) as caught:
        await check(_ctx({"auth_time": int(time.time()) - 120}))

    assert caught.value.details["redirect_url"] == "http://app/auth/step-up"


async def test_a_token_without_auth_time_is_refused() -> None:
    check = require_step_up(max_age_seconds=300)

    with pytest.raises(PermissionDenied):
        await check(_ctx({}))


async def test_the_required_acr_must_match() -> None:
    check = require_step_up(max_age_seconds=300, required_acr="gold")

    await check(_ctx({"auth_time": int(time.time()), "acr": "gold"}))
    with pytest.raises(PermissionDenied, match="gold"):
        await check(_ctx({"auth_time": int(time.time()), "acr": "silver"}))


def _local_ctx(elevated_until: float | None = None) -> ActionContext:
    claims = {"iss": "rhosocial-user", "sub": "7"}
    if elevated_until is not None:
        claims[ELEVATED_UNTIL_CLAIM] = elevated_until
    return ActionContext(identity=Principal(subject="7", scopes=frozenset(), claims=claims))


async def test_local_mode_accepts_an_unexpired_session_deadline() -> None:
    """The local session owns its step-up TTL; only its deadline is evidence."""
    check = require_step_up(local=True, max_age_seconds=1, step_up_url="http://app/auth/step-up")

    # Deliberately older than max_age: local mode does not reinterpret the
    # session's TTL with the token's max-age budget.
    await check(_local_ctx(time.time() + 300))


async def test_local_mode_refuses_a_missing_or_expired_deadline() -> None:
    check = require_step_up(local=True, step_up_url="http://app/auth/step-up")

    with pytest.raises(PermissionDenied) as caught:
        await check(_local_ctx())
    assert caught.value.details["redirect_url"] == "http://app/auth/step-up"

    with pytest.raises(PermissionDenied):
        await check(_local_ctx(time.time() - 1))


async def test_local_mode_ignores_token_claims() -> None:
    """auth_time/acr are a token's vocabulary; a session has neither."""
    check = require_step_up(local=True, required_acr="gold")

    with pytest.raises(PermissionDenied):
        await check(_ctx({"auth_time": int(time.time()), "acr": "gold"}))
