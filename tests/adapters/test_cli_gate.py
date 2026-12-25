# tests/adapters/test_cli_gate.py
"""The CLI is authorised by database access, not by a protocol credential.

Only the protocol surfaces (REST, MCP) authenticate a request. These tests pin
the two commands that would otherwise look like they needed one: ``credential``
and ``serve webhook``. The webhook receiver authenticates GitHub by signature,
so it starts regardless of which identity the REST listener runs.
"""

from __future__ import annotations

import pytest

from rhosocial.github_actions_tracker.adapters.cli import main as cli


def test_serve_webhook_starts_without_a_bearer_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The webhook receiver authenticates GitHub, not the operator."""
    from rhosocial.github_actions_tracker.adapters.cli.commands import serve

    seen: dict[str, list[str]] = {}

    def fake_serve(args: object) -> None:
        seen["service"] = args.service  # type: ignore[attr-defined]

    monkeypatch.setattr(serve, "run", fake_serve)

    cli.main(["serve", "webhook"])

    assert seen == {"service": ["webhook"]}


def test_credential_runs_without_a_bearer_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The credential command manages the database; no token is its input."""
    called: list[str] = []

    def fake_run_with_db(runner: object, args: object) -> None:
        called.append("dispatched")

    monkeypatch.setattr(cli, "_run_with_db", fake_run_with_db)

    cli.main(["credential", "pat", "list"])

    assert called == ["dispatched"]


def test_serve_keeps_the_service_logging_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    """`serve` must not inherit the CLI's quiet WARNING default."""
    import logging

    from rhosocial.github_actions_tracker.adapters.cli.commands import serve

    seen: dict[str, list[str]] = {}

    def fake_serve(args: object) -> None:
        seen["service"] = args.service  # type: ignore[attr-defined]

    monkeypatch.setattr(serve, "run", fake_serve)

    before = logging.root.manager.disable
    cli.main(["serve", "webhook"])

    assert seen == {"service": ["webhook"]}
    assert logging.root.manager.disable == before
