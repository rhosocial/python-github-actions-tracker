# tests/adapters/test_mcp_auth_before_db.py
"""The MCP listener's request path, measured: probes first, SDK credentials own.

``serve mcp`` is its own process with its own pool, and the wrapper that binds a
connection to every request used to be the *first* thing that ran. A caller with
no bearer token therefore held a pooled connection for as long as the SDK took
to work out that they had none.

Credential verification now has one answer in both modes -- a JWKS verification
or a ``local_tokens`` row read -- so it belongs to the SDK, and this wrapper does
not guess about a token it cannot check synchronously. What it still owns is the
order: liveness, readiness, metrics and the RFC 9728 document are answered
before any pool is touched, and everything else is forwarded.

The pool is patched in every case, including the ones expected to refuse: a test
that reached the real one would spend its life waiting for a server that is not
there instead of failing the assertion it was written for.
"""

from __future__ import annotations

import asyncio
import importlib
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from rhosocial.agentplane import PRM_PATH

from rhosocial.github_actions_tracker.adapters.mcp.server import (
    _DatabaseBoundApp,
    _UnboundContainer,
)

db_module = importlib.import_module("rhosocial.github_actions_tracker.database")


class CountingDatabase:
    """A database seam that counts the connections a request takes."""

    def __init__(self) -> None:
        self.acquisitions = 0

    @asynccontextmanager
    async def connection(self):
        self.acquisitions += 1
        yield object()

    async def close(self) -> None:
        return None


class _Inner:
    """The SDK's app: it owns every credential decision."""

    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        self.calls += 1
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": b"{}"})


@pytest.fixture
def database(monkeypatch: pytest.MonkeyPatch) -> CountingDatabase:
    """A counting pool, installed where the app would open its own."""
    counting = CountingDatabase()

    async def fake_create(cls, settings: Any = None) -> CountingDatabase:
        return counting

    monkeypatch.setattr(db_module.Database, "create", classmethod(fake_create))
    return counting


def _scope(headers: list[tuple[bytes, bytes]] | None = None) -> dict[str, Any]:
    return {
        "type": "http",
        "method": "POST",
        "path": "/mcp",
        "headers": headers or [],
        "scheme": "https",
    }


def _probe_scope(path: str) -> dict[str, Any]:
    return {"type": "http", "method": "GET", "path": path, "headers": [], "scheme": "https"}


async def _receive() -> dict[str, Any]:
    return {"type": "http.request"}


async def _noop(message: dict[str, Any]) -> None:
    return None


def _app(inner: _Inner, *, bound: bool = True) -> Any:
    """The listener under test, with its services already built when asked."""
    services = _UnboundContainer()
    if bound:
        services.bind(SimpleNamespace(readiness=_readiness, bound=True))
    return _DatabaseBoundApp(inner, services)


async def _readiness(**kwargs: Any) -> dict[str, Any]:
    return {"ready": True, "checks": {"database": "ok"}}


def _run(app: Any, scope: dict[str, Any]) -> dict[str, Any]:
    """Drive one request and return the response it started, as ``{"status": N}``."""
    started: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            started.append(message)

    asyncio.run(app(scope, _receive, send))
    return {"status": started[0]["status"]} if started else {}


# -- credentials belong to the SDK --------------------------------------------


def test_an_unauthenticated_call_reaches_the_sdk(database: CountingDatabase) -> None:
    """No credential is not this layer's refusal to make: the SDK answers 401."""
    inner = _Inner()
    app = _app(inner)

    assert _run(app, _scope()) == {"status": 401}
    assert inner.calls == 1
    # No credential, no identity read: the SDK decides what to do with an
    # absent bearer, and this wrapper opened nothing on its behalf.
    assert database.acquisitions == 0


def test_an_unknown_bearer_reaches_the_sdk(database: CountingDatabase) -> None:
    inner = _Inner()
    app = _app(inner)

    assert _run(app, _scope([(b"authorization", b"Bearer not-issued")])) == {"status": 401}
    assert inner.calls == 1


# -- the probes, which are exempt by necessity ---------------------------------


def test_a_probe_is_answered_before_the_pool(database: CountingDatabase) -> None:
    """Liveness must answer for an orchestrator that holds no credential."""
    inner = _Inner()
    app = _app(inner)

    assert _run(app, _probe_scope("/livez")) == {"status": 200}
    assert inner.calls == 0
    assert database.acquisitions == 0


def test_the_mcp_readiness_names_its_surface() -> None:
    """MCP answers with its own credential, so its readiness is its own."""
    asked: list[str] = []

    async def readiness(**kwargs: Any) -> dict[str, Any]:
        asked.append(kwargs.get("surface", ""))
        return {"ready": True, "checks": {"database": "ok"}}

    app = _DatabaseBoundApp(_Inner(), SimpleNamespace(bound=True, readiness=readiness))

    assert _run(app, _probe_scope("/healthz")) == {"status": 200}
    assert asked == ["mcp"]


def test_a_probe_is_answered_before_the_pool_is_opened(database: CountingDatabase) -> None:
    """A readiness probe with services already built takes no connection."""
    app = _app(_Inner())

    assert _run(app, _probe_scope("/readyz")) == {"status": 200}
    assert database.acquisitions == 0


def test_discovery_is_answered_without_the_pool(database: CountingDatabase) -> None:
    """The PRM document is anonymous and needs no database round trip."""
    inner = _Inner()
    app = _app(inner)

    assert _run(app, _probe_scope(PRM_PATH)) == {"status": 401}
    assert inner.calls == 1, "the SDK's ResourceEndpoints answers (here: this fake)"
    assert database.acquisitions == 0
