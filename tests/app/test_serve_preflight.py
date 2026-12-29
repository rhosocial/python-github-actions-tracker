# tests/app/test_serve_preflight.py
"""The startup preflight borrows a pooled connection, and bounds it.

``serve`` used to construct a bare backend of its own to prove the database was
reachable -- a second place that spelled the connection coordinates, and one
that bypassed the pool every listener would use. ``Database.probe`` replaces it:
one acquisition through the same pool path, with nothing warmed and the driver's
connect timeout pinned, so an unreachable host is reported in seconds instead of
after TCP gives up.

The pool is stubbed here: what is asserted is the shape of the request, not a
server.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

import pytest

from rhosocial.github_actions_tracker import database as database_module
from rhosocial.github_actions_tracker.config import DatabaseSettings, Settings
from rhosocial.github_actions_tracker.database import Database

#: What the preflight pins; the assertion below reads it back from the config.
PREFLIGHT_TIMEOUT = 5.0


def _settings() -> Settings:
    return Settings(database=DatabaseSettings(host="db.internal", port=5432, database="ghat"))


class _RecordingPool:
    """A pool that records one borrow, and answers ``ping`` without a server."""

    def __init__(self, config: Any) -> None:
        self.config = config
        self.borrows = 0
        self.pings = 0
        self.closed = False

    @asynccontextmanager
    async def connection(self, timeout: float | None = None):  # noqa: ANN202
        pool = self
        self.borrows += 1

        class _Backend:
            async def ping(self) -> None:
                # ``self`` is the stub backend; the owning pool counts the call.
                pool.pings += 1

        yield _Backend()

    async def close(self) -> None:
        self.closed = True

    @property
    def is_closed(self) -> bool:
        return self.closed


@pytest.mark.asyncio
async def test_the_preflight_borrows_one_connection_and_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: dict[str, _RecordingPool] = {}

    async def fake_create(config: Any) -> _RecordingPool:
        pool = _RecordingPool(config)
        recorded["pool"] = pool
        return pool

    monkeypatch.setattr(database_module.AsyncBackendPool, "create", fake_create)

    await Database.probe(_settings(), connect_timeout=PREFLIGHT_TIMEOUT)

    pool = recorded["pool"]
    assert pool.config.min_size == 0, "warming connections would spend the driver's own timeout"
    assert pool.config.max_size == 1
    assert pool.config.timeout == PREFLIGHT_TIMEOUT
    assert pool.borrows == 1
    assert pool.pings == 1
    assert pool.closed is True

    # The same coordinates the listeners will use, with the driver bound pinned.
    backend = pool.config.backend_factory()
    assert backend.config.connect_timeout == int(PREFLIGHT_TIMEOUT)
