# tests/adapters/test_agentplane_storage.py
"""A1.3 slice 2: the tracker Database as an agentplane storage seam.

The adapter is deliberately thin: it translates method names and the schema
vocabulary. These tests pin that it delegates (does not pool), maps ping
failures to ``False`` (a probe answers, it never raises), and parses the
tracker's schema-state string.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from rhosocial.agentplane import SchemaState

from rhosocial.github_actions_tracker.agentplane_app import TrackerStorage


class _FakeDatabase:
    def __init__(self) -> None:
        self.connection_timeouts: list[float | None] = []
        self.ping_timeouts: list[float] = []
        self.ping_error: Exception | None = None

    @asynccontextmanager
    async def connection(self, *, timeout: float | None = None):
        self.connection_timeouts.append(timeout)
        yield "backend"

    async def ping(self, *, timeout: float = 2.0) -> None:
        self.ping_timeouts.append(timeout)
        if self.ping_error is not None:
            raise self.ping_error


def test_connection_is_delegated_with_the_timeout() -> None:
    database = _FakeDatabase()
    storage = TrackerStorage(database)

    async def run() -> object:
        async with storage.connection(timeout=1.5) as handle:
            return handle

    assert asyncio.run(run()) == "backend"
    assert database.connection_timeouts == [1.5]
    assert storage.prefix == "ghat_"


def test_ping_maps_timeout_and_failure() -> None:
    database = _FakeDatabase()
    storage = TrackerStorage(database)
    assert asyncio.run(storage.ping(timeout_seconds=0.5)) is True
    assert database.ping_timeouts == [0.5]

    database.ping_error = RuntimeError("refused")
    assert asyncio.run(storage.ping()) is False


def test_no_database_is_a_noop_scope() -> None:
    storage = TrackerStorage()

    async def run() -> object:
        async with storage.connection() as handle:
            return handle

    assert asyncio.run(run()) is None
    assert asyncio.run(storage.ping()) is True
    assert storage.schema_state() == SchemaState(not_applicable=True)


def test_schema_state_vocabulary() -> None:
    assert TrackerStorage(schema_state="ok").schema_state() == SchemaState()
    assert TrackerStorage(schema_state="missing: ghat_jobs, ghat_runs").schema_state() == (
        SchemaState(missing_tables=("ghat_jobs", "ghat_runs"))
    )
    assert TrackerStorage(schema_state="unknown (TimeoutError)").schema_state() == (
        SchemaState(not_applicable=True)
    )
