# tests/adapters/test_cli_webhook_status.py
"""A webhook status read is a typed view, and it never carries the secret.

``repo subscribe`` prints the hook's state right after registering a secret, so
the status answer is read by the CLI as attributes. The type is also the guard:
a name-based ``describe()`` dictionary can gain a key by accident, while this
model has no field a secret could travel in.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from rhosocial.github_actions_tracker.adapters.cli.commands import repo as repo_command
from rhosocial.github_actions_tracker.views import WebhookStatusView


class _RepositoryService:
    """The two calls ``subscribe`` makes, and no database behind them."""

    def __init__(self, status: WebhookStatusView) -> None:
        self._status = status
        self.calls: list[str] = []

    async def subscribe_repository(self, **kwargs: object) -> SimpleNamespace:
        self.calls.append("subscribe")
        return SimpleNamespace(full_name=str(kwargs["full_name"]))

    async def webhook_status(self, full_name: str) -> WebhookStatusView:
        self.calls.append(f"status:{full_name}")
        return self._status

    async def reveal_secret(self, full_name: str) -> str:
        self.calls.append(f"reveal:{full_name}")
        return "the-secret"


def _args() -> argparse.Namespace:
    return argparse.Namespace(
        repo_command="subscribe",
        name="acme/demo",
        credential=None,
        format="text",
        verbose=False,
        webhook_secret_file=None,
        no_hook=False,
    )


def _subscribe(status: WebhookStatusView, capsys) -> tuple[list[str], str]:
    service = _RepositoryService(status)
    asyncio.run(repo_command.run(_args(), SimpleNamespace(repository=service)))
    return service.calls, capsys.readouterr().out


def test_a_pushed_secret_is_reported_from_the_typed_state(capsys) -> None:
    status = WebhookStatusView(
        repository="acme/demo",
        configured=True,
        state="pushed",
        webhook_id=11,
        pending=False,
    )

    calls, output = _subscribe(status, capsys)

    assert calls == ["subscribe", "status:acme/demo"]
    assert "Webhook secret: pushed to the GitHub hook." in output


def test_an_unconfigured_repository_stops_at_the_subscription(capsys) -> None:
    status = WebhookStatusView(repository="acme/demo", hint="run: webhook rotate-secret")

    calls, output = _subscribe(status, capsys)

    assert calls == ["subscribe", "status:acme/demo"]
    assert "Webhook secret" not in output


def test_the_view_has_no_field_a_secret_could_travel_in() -> None:
    assert set(WebhookStatusView.model_fields) == {
        "repository",
        "configured",
        "state",
        "webhook_id",
        "pending",
        "updated_at",
        "hint",
    }
    assert "secret" not in WebhookStatusView.model_fields


def test_an_unconfigured_answer_carries_only_what_it_read() -> None:
    """The CLI prints the wire form, so it must not gain the empty hook columns."""
    status = WebhookStatusView(
        repository="acme/demo",
        configured=False,
        hint="No webhook secret is registered. Run: webhook rotate-secret --name acme/demo",
    )

    assert status.as_dict() == {
        "repository": "acme/demo",
        "configured": False,
        "hint": "No webhook secret is registered. Run: webhook rotate-secret --name acme/demo",
    }


def test_a_configured_answer_carries_the_hook_state() -> None:
    status = WebhookStatusView(
        repository="acme/demo",
        configured=True,
        state="pending_user",
        webhook_id=None,
        pending=True,
        updated_at=datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc),
    )

    assert status.as_dict() == {
        "repository": "acme/demo",
        "configured": True,
        "state": "pending_user",
        "webhook_id": None,
        "pending": True,
        "updated_at": "2026-12-29T10:00:00Z",
    }
