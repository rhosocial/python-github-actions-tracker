# tests/adapters/test_task_page_static.py
"""The task page, rendered from real templates: structure without a browser.

What a person must see is fixed by the plan: the agent's reason (labelled
unverified), the read-only target, the form the action needs, and a decline
button. Rendering the template with a real task is enough to check those
things -- no database, no HTTP, no sign-in.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from rhosocial.github_actions_tracker.adapters.web.i18n import translations
from rhosocial.github_actions_tracker.adapters.web.self_service import _environment
from rhosocial.github_actions_tracker.controllers.user_task import TaskView

_NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)


def _render(action_id: str, *, extra: dict | None = None) -> str:
    view = TaskView(
        uuid="abc123",
        url="https://tracker.example/admin/tasks/abc123",
        action_id=action_id,
        target=extra or {"repository": "owner/repo"},
        target_key="owner/repo",
        intent="The assistant needs this repository's CI.",
        subject="42",
        state="pending",
        source=None,
        outcome=None,
        created_at=_NOW,
        expires_at=_NOW + timedelta(minutes=15),
    )
    return (
        _environment("en")
        .get_template("task.html")
        .render(
            locale="en",
            gettext=translations("en").gettext,
            static_prefix="/admin/tasks",
            webui_base="/static/webui",
            locale_prefix="",
            home_url="/admin/tasks/",
            nav=[],
            task=view,
            terminal=False,
            needs_secret=action_id in ("pat_add", "pat_update"),
            csrf_token="csrf",
            csrf_field="csrf_token",
        )
    )


def test_the_page_shows_the_reason_and_calls_it_unverified() -> None:
    page = _render("repo_register")
    assert "The assistant needs this repository" in page
    assert "has not been verified" in page


def test_the_target_is_read_only_context_not_an_input() -> None:
    page = _render("repo_register")
    assert "owner/repo" in page
    assert 'name="repository"' not in page


def test_a_pat_task_asks_for_the_secret_and_a_repo_task_does_not() -> None:
    pat = _render("pat_add", extra={"credential_name": "work"})
    repo = _render("repo_register")
    assert 'name="token"' in pat
    assert 'type="password"' in pat
    assert 'name="token"' not in repo


def test_both_submissions_are_one_action_on_one_target() -> None:
    page = _render("repo_register")
    assert 'action="/admin/tasks/abc123/complete"' in page
    assert 'action="/admin/tasks/abc123/decline"' in page
    assert 'name="csrf_token"' in page
