# tests/adapters/test_step_up.py
"""Step-up is evidence from the verified token, not a page that says "yes"."""

from __future__ import annotations

import time

import pytest
from rhosocial.agentplane import ActionContext, PermissionDenied, Principal

from rhosocial.github_actions_tracker.agentplane_app import require_step_up


def _ctx(claims: dict) -> ActionContext:
    return ActionContext(
        identity=Principal(
            subject="alice", scopes=frozenset(), claims=dict(claims)
        )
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
