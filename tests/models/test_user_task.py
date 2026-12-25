# tests/models/test_user_task.py
"""The HITL task's state machine: three stored states, expiry derived.

The row is small on purpose, and so is its rule set: ``pending`` is the only
state a page may act on; ``completed`` and ``declined`` are terminal; a pending
row past ``expires_at`` *reads* as expired without anything writing that value.
Failure is not a state -- it is ``completed`` with ``outcome.status = failed``.

No database is involved: these tests pin the vocabulary and the derivation, which
is all the model owns.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from rhosocial.github_actions_tracker.models.user_task import (
    OUTCOME_STATUSES,
    SOURCES,
    STATE_COMPLETED,
    STATE_DECLINED,
    STATE_EXPIRED,
    STATE_PENDING,
    STORED_STATES,
    TERMINAL_STATES,
    AsyncUserTask,
    UserTask,
)

_NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)


def _task(cls: type) -> object:
    """A pending task the two twins can both be built from."""
    task = cls()
    task.state = STATE_PENDING
    task.expires_at = _NOW + timedelta(minutes=15)
    return task


def test_the_vocabulary_is_what_the_plan_says() -> None:
    assert STORED_STATES == (STATE_PENDING, STATE_COMPLETED, STATE_DECLINED)
    assert TERMINAL_STATES == frozenset({STATE_COMPLETED, STATE_DECLINED, STATE_EXPIRED})
    assert SOURCES == ("executed", "observed")
    assert OUTCOME_STATUSES == ("succeeded", "failed")


def test_a_pending_task_before_its_deadline_is_pending() -> None:
    task = _task(UserTask)
    assert task.effective_state(_NOW) == STATE_PENDING
    assert not task.is_terminal


def test_a_pending_task_past_its_deadline_reads_as_expired() -> None:
    task = _task(UserTask)
    later = task.expires_at + timedelta(seconds=1)
    assert task.effective_state(later) == STATE_EXPIRED
    # The stored value is untouched: expiry is a read, not a write.
    assert task.state == STATE_PENDING


def test_a_completed_task_is_terminal_and_never_expires() -> None:
    task = _task(UserTask)
    task.state = STATE_COMPLETED
    task.outcome = {"status": "failed", "error_code": "github_refused"}
    later = task.expires_at + timedelta(hours=1)
    assert task.effective_state(later) == STATE_COMPLETED
    assert task.is_terminal


def test_a_declined_task_is_terminal() -> None:
    task = _task(UserTask)
    task.state = STATE_DECLINED
    assert task.effective_state(_NOW) == STATE_DECLINED
    assert task.is_terminal


def test_an_unrecognised_state_reads_as_expired() -> None:
    task = _task(UserTask)
    task.state = "approved"  # a value this table never writes
    assert task.effective_state(_NOW) == STATE_EXPIRED


@pytest.mark.parametrize("cls", [UserTask, AsyncUserTask])
def test_the_twins_agree(cls: type) -> None:
    task = _task(cls)
    assert task.effective_state(_NOW) == STATE_PENDING
    task.state = STATE_COMPLETED
    assert task.effective_state(_NOW) == STATE_COMPLETED
