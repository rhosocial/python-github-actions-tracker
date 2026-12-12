# tests/adapters/test_agentplane_cli.py
"""A1.3 slice 6: the ``status`` CLI command through the agentplane shell.

The old command and the new action share ``status_payload``; the shell adds
ActionSpec declaration and the per-action human renderer. Both output modes
must stay byte-identical to the legacy command.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import json
from types import SimpleNamespace

from rhosocial.agentplane.shell.cli.async_ import AsyncCliShell

from rhosocial.github_actions_tracker.adapters.cli.commands import status as status_command
from rhosocial.github_actions_tracker.agentplane_app import build_cli_application


def _status() -> SimpleNamespace:
    return SimpleNamespace(
        run_id=7,
        status="completed",
        conclusion="success",
        branch="main",
        commit_sha="abc123",
        commit_message="fix things",
        actor="alice",
        started_at=None,
        completed_at=None,
        duration_seconds=12,
        timings=SimpleNamespace(as_dict=lambda: {"queue_seconds": 1}),
        jobs=[SimpleNamespace(name="test", status="completed", conclusion="success")],
    )


class _Query:
    async def get_run_status(self, *, repository: str, run_id: int) -> SimpleNamespace:
        assert repository == "acme/demo"
        assert run_id == 7
        return _status()


def _legacy_output(fmt: str) -> str:
    buffer = io.StringIO()
    args = argparse.Namespace(repo="acme/demo", run_id=7, format=fmt)
    container = SimpleNamespace(query=_Query())
    with contextlib.redirect_stdout(buffer):
        asyncio.run(status_command.run(args, container))
    return buffer.getvalue()


def _agentplane_output(argv: list[str]) -> str:
    out = io.StringIO()
    shell = AsyncCliShell(prog="test", out=out)
    container = SimpleNamespace(query=_Query())
    build_cli_application(container).mount_async_cli(shell)
    assert shell.execute(argv) == 0
    return out.getvalue()


def test_text_output_matches_the_legacy_command() -> None:
    legacy = _legacy_output("text")
    migrated = _agentplane_output(["status", "--repo", "acme/demo", "--run-id", "7"])
    assert migrated.strip() == legacy.strip()
    assert "Run ID: 7" in migrated


def test_json_output_matches_the_legacy_command() -> None:
    legacy = json.loads(_legacy_output("json"))
    migrated = json.loads(
        _agentplane_output(["status", "--repo", "acme/demo", "--run-id", "7", "--json"])
    )
    assert migrated == legacy
    assert migrated["jobs"][0]["name"] == "test"


def test_missing_required_input_is_an_exit_code_2() -> None:
    out = io.StringIO()
    err = io.StringIO()
    shell = AsyncCliShell(prog="test", out=out, err=err)
    build_cli_application(SimpleNamespace(query=_Query())).mount_async_cli(shell)
    assert shell.execute(["status", "--repo", "acme/demo"]) == 2
