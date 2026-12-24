# tests/cli/test_db_init_introspects.py
"""`db init` must introspect the backend before it applies any statement.

Every statement is rendered by the dialect, and a partition or identity clause is
gated on the server version -- which the dialect only learns in
``introspect_and_adapt()``. The service path gets this from the pool, and the test
fixture calls it explicitly, so a CLI path that skips it passes local tests but
fails on a real ``db init`` against a fresh database (as CI caught). This pins the
call order without needing a live server.
"""

from __future__ import annotations

import argparse
from typing import Any

from rhosocial.github_actions_tracker.adapters.cli import db as cli_db


class _RecordingBackend:
    def __init__(self, calls: list[str]) -> None:
        self._calls = calls
        # The dialect object itself is irrelevant here: provisioning is replaced
        # by a recorder, and all this test pins is when it runs.
        self.dialect = object()

    async def connect(self) -> None:
        self._calls.append("connect")

    async def introspect_and_adapt(self) -> None:
        self._calls.append("introspect")

    async def disconnect(self) -> None:
        self._calls.append("disconnect")


class _NoopServer:
    def __init__(self, calls: list[str]) -> None:
        self._calls = calls

    async def ensure(self) -> bool:
        self._calls.append("ensure_database")
        return False


class _RecordingProvisioning:
    """Stands in for provisioning; records that it applied, and when."""

    def __init__(self, calls: list[str]) -> None:
        self._calls = calls

    def __call__(self, dialect: Any, schema: str) -> _RecordingProvisioning:
        self._calls.append("provisioning_built")
        return self

    async def create_all(self, backend: Any) -> tuple[str, ...]:
        self._calls.append("create_all")
        return ()


def test_db_init_introspects_before_the_named_queries_apply(monkeypatch: Any) -> None:
    calls: list[str] = []

    class _Config:
        database = "d"

    monkeypatch.setattr(cli_db, "get_connection_config", lambda: _Config())
    monkeypatch.setattr(cli_db, "AsyncPostgresBackend", lambda **_: _RecordingBackend(calls))
    monkeypatch.setattr(
        "rhosocial.github_actions_tracker.database.PostgresServer",
        lambda *_: _NoopServer(calls),
    )
    monkeypatch.setattr(cli_db, "Provisioning", _RecordingProvisioning(calls))

    args = argparse.Namespace(no_create_database=False, maintenance_db="postgres")
    cli_db._run(cli_db.cmd_init(args))

    assert "introspect" in calls, "db init skipped introspection; the DDL will fail"
    assert calls.index("connect") < calls.index("introspect") < calls.index("create_all")
    assert calls[-1] == "disconnect"
