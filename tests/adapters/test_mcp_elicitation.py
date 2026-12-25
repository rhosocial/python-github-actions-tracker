# tests/adapters/test_mcp_elicitation.py
"""MCP URL elicitation over the real transport: default fallback, and the session.

Two deployments are pinned here, because the difference between them is the
whole point of the switch:

* default (stateless 2026-07-28): ``delegated_request`` answers immediately with
  the link, the host is never asked to present anything, and there is no
  session to keep;
* ``backchannel`` on (stateful 2025-era session): ``initialize`` negotiates
  ``2025-11-25`` and returns an ``Mcp-Session-Id``, the tool suspends while the
  client's elicitation callback answers, and the completion notification only
  reaches the session that was actually shown the link.

The app is the real one (``create_mcp_app``), driven by the MCP SDK's own
client over a real loopback socket -- an in-process ASGI transport buffers the
response until the app returns, which deadlocks on the very feature under test.
The delegated store is the process-local one and the database is stubbed out:
this file is about the protocol, not about persistence (the store contract has
its own tests, and the PostgreSQL-backed one runs with the DB suite).
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import socket
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
import uvicorn
from agentplane_support import LOCAL_TOKEN, AcceptingLocalIdentity
from mcp import types
from mcp.client.session import ClientRequestContext, ClientSession
from mcp.client.streamable_http import streamable_http_client

from rhosocial.github_actions_tracker.adapters.mcp import server as mcp_server
from rhosocial.github_actions_tracker.agentplane_app import (
    DELEGATED_PURPOSES,
    UPDATE_PAT_PURPOSE,
    build_delegated_store,
)

#: The subject the injected local identity answers with, so the delegated
#: link the tools issue and the test's decision name the same person.
DEV_SUBJECT = "1"

#: The authenticated branches pick their resource from the environment; these
#: tests exercise the anonymous development branch, so nothing is set.
AUTH_VARIABLES = (
    "GHAT_OAUTH_ISSUER",
    "GHAT_OAUTH_AUDIENCE",
    "GHAT_RESOURCE_URL",
    "GHAT_IDENTITY_SYSTEM",
    "GHAT_IDENTITY_OAUTH_ISSUER",
    "GHAT_IDENTITY_OAUTH_AUDIENCE",
    "GHAT_IDENTITY_OAUTH_JWKS_URI",
    "GHAT_IDENTITY_RESOURCE",
    "GHAT_PUBLIC_URL",
    "GHAT_DELEGATED_WEB_URL",
)

db_module = importlib.import_module("rhosocial.github_actions_tracker.database")


class _NoPool:
    """Stands in for the process pool; no tool in this file reads a row."""

    async def close(self) -> None:
        return None


@pytest.fixture(autouse=True)
def _local_deployment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Local mode, no external resource, and no real database."""
    for name in AUTH_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GHAT_IDENTITY_SYSTEM", "local")

    async def create(cls: Any, settings: Any = None) -> _NoPool:
        return _NoPool()

    monkeypatch.setattr(db_module.Database, "create", classmethod(create))


def _app(*, backchannel: bool, store: Any) -> Any:
    """The real MCP app, built the way ``serve mcp`` builds it.

    The container is pre-bound so the wrapper does not try to construct
    controllers: the delegated tools only need the store they were mounted with.
    """
    return mcp_server.create_mcp_app(
        container=SimpleNamespace(local_identity=AcceptingLocalIdentity()),
        delegated_store=store,
        backchannel=backchannel,
        session_idle_timeout=3600.0,
    )


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextlib.asynccontextmanager
async def _live(app: Any) -> AsyncIterator[str]:
    """A real HTTP listener around *app*, on a loopback ephemeral port."""
    port = _free_port()
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        log_config=None,
        access_log=False,
        lifespan="on",
    )
    server = uvicorn.Server(config)
    # pytest owns the process's signal handlers; uvicorn's own are for `serve`.
    server.capture_signals = lambda: contextlib.nullcontext()  # type: ignore[method-assign]
    task = asyncio.create_task(server.serve())
    try:
        for _ in range(200):
            if server.started:
                break
            await asyncio.sleep(0.05)
        else:  # pragma: no cover - a startup failure is not a test result
            raise RuntimeError("uvicorn did not start")
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


def _request_arguments() -> dict[str, Any]:
    return {
        "purpose": UPDATE_PAT_PURPOSE,
        "credential_name": "alice-pat",
        "reason_codes": ["pat_expired"],
    }


def _payload(result: Any) -> dict[str, Any]:
    assert result.content, "the tool returned no content"
    return json.loads(result.content[0].text)


def _complete_watcher(received: list[str]) -> Any:
    """Record ``notifications/elicitation/complete`` from the client's message stream.

    At ``2025-11-25`` the notification is part of the core protocol, so the
    session routes it to ``message_handler`` rather than to a vendor binding.
    """

    async def watch(message: Any) -> None:
        if isinstance(message, types.ElicitCompleteNotification):
            received.append(message.params.elicitation_id)

    return watch


# --- default transport --------------------------------------------------------


async def test_the_default_transport_returns_the_link_without_asking() -> None:
    """No session, no back channel, no elicitation: the URL is the answer."""
    store = build_delegated_store(base_url="https://web.example")
    asked: list[types.ElicitRequestParams] = []

    async def answer(
        context: ClientRequestContext, params: types.ElicitRequestParams
    ) -> types.ElicitResult:
        asked.append(params)
        return types.ElicitResult(action="accept")

    app = _app(backchannel=False, store=store)

    async with _live(app) as base:
        async with httpx2.AsyncClient(
            trust_env=False,
            headers={"Authorization": f"Bearer {LOCAL_TOKEN}"},
        ) as http:
            async with streamable_http_client(f"{base}/mcp", http_client=http) as (read, write):
                async with ClientSession(read, write, elicitation_callback=answer) as session:
                    await session.initialize()
                    result = await session.call_tool("delegated_request", _request_arguments())

    payload = _payload(result)
    assert payload["url"].startswith("https://web.example/auth/delegated/")
    assert payload["display_origin"] == "https://web.example"
    assert "elicitation" not in payload
    assert asked == []
    assert await store.state(payload["uuid"]) == "pending"


# --- stateful back channel ----------------------------------------------------


async def test_a_session_presents_the_link_and_is_told_the_outcome() -> None:
    """The whole round trip, in one session: elicit, decide, wait, complete."""
    store = build_delegated_store(base_url="https://web.example")
    asked: list[types.ElicitRequestParams] = []
    completed: list[str] = []

    async def answer(
        context: ClientRequestContext, params: types.ElicitRequestParams
    ) -> types.ElicitResult:
        asked.append(params)
        return types.ElicitResult(action="accept")

    app = _app(backchannel=True, store=store)

    async with _live(app) as base:
        async with httpx2.AsyncClient(
            trust_env=False,
            headers={"Authorization": f"Bearer {LOCAL_TOKEN}"},
        ) as http:
            async with streamable_http_client(f"{base}/mcp", http_client=http) as (read, write):
                async with ClientSession(
                    read,
                    write,
                    elicitation_callback=answer,
                    message_handler=_complete_watcher(completed),
                ) as session:
                    await session.initialize()
                    assert session.protocol_version == "2025-11-25"

                    issued = _payload(
                        await session.call_tool("delegated_request", _request_arguments())
                    )
                    assert issued["elicitation"] == {"action": "accept"}
                    assert len(asked) == 1
                    params = asked[0]
                    assert isinstance(params, types.ElicitRequestURLParams)
                    assert params.mode == "url"
                    assert params.url == issued["url"]
                    assert params.elicitation_id == issued["uuid"]
                    # The tool's answer did not decide anything.
                    assert await store.state(issued["uuid"]) == "pending"

                    await store.decide(issued["uuid"], decision="approve", subject=DEV_SUBJECT)
                    waited = _payload(
                        await session.call_tool(
                            "delegated_wait", {"token": issued["uuid"], "timeout": 5}
                        )
                    )
                    assert waited == {
                        "status": "completed",
                        "data": {"uuid": issued["uuid"]},
                    }
                    await _until(lambda: bool(completed), "the completion notification")

                    # Reading a terminal state again is one more read, not one
                    # more notification.
                    again = _payload(
                        await session.call_tool(
                            "delegated_wait", {"token": issued["uuid"], "timeout": 5}
                        )
                    )
                    assert again == waited

    assert completed == [issued["uuid"]]
    assert len(asked) == 1


async def test_another_session_is_not_told_about_a_link_it_never_saw() -> None:
    """The notification follows the conversation that was asked, not whoever polls."""
    store = build_delegated_store(base_url="https://web.example")
    asked: list[types.ElicitRequestParams] = []
    completed_first: list[str] = []
    completed_second: list[str] = []

    async def answer(
        context: ClientRequestContext, params: types.ElicitRequestParams
    ) -> types.ElicitResult:
        asked.append(params)
        return types.ElicitResult(action="accept")

    app = _app(backchannel=True, store=store)

    async with _live(app) as base:
        async with httpx2.AsyncClient(
            trust_env=False,
            headers={"Authorization": f"Bearer {LOCAL_TOKEN}"},
        ) as http:
            first_session = streamable_http_client(f"{base}/mcp", http_client=http)

            async with first_session as (read, write):
                async with ClientSession(
                    read,
                    write,
                    elicitation_callback=answer,
                    message_handler=_complete_watcher(completed_first),
                ) as first:
                    await first.initialize()
                    issued = _payload(
                        await first.call_tool("delegated_request", _request_arguments())
                    )
                    await store.decide(issued["uuid"], decision="approve", subject=DEV_SUBJECT)

                    async with streamable_http_client(f"{base}/mcp", http_client=http) as (
                        other_read,
                        other_write,
                    ):
                        async with ClientSession(
                            other_read,
                            other_write,
                            message_handler=_complete_watcher(completed_second),
                        ) as second:
                            await second.initialize()
                            other = _payload(
                                await second.call_tool(
                                    "delegated_wait",
                                    {"token": issued["uuid"], "timeout": 5},
                                )
                            )
                            assert other["status"] == "completed"
                            # Nothing to tell this session, and nothing to take
                            # from the one that was asked.
                            await _settle()
                            assert completed_second == []

                    mine = _payload(
                        await first.call_tool(
                            "delegated_wait", {"token": issued["uuid"], "timeout": 5}
                        )
                    )
                    assert mine["status"] == "completed"
                    await _until(lambda: bool(completed_first), "the completion notification")

    assert completed_first == [issued["uuid"]]
    assert completed_second == []


async def _until(predicate: Any, what: str, *, timeout: float = 5.0) -> None:
    """Wait briefly for an asynchronous effect; a missing one fails the test."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    pytest.fail(f"{what} did not arrive within {timeout} seconds")


async def _settle(*, grace: float = 0.5) -> None:
    """Give a notification that must not come the chance to arrive."""
    await asyncio.sleep(grace)


def test_the_delegated_purposes_include_the_one_used_here() -> None:
    """A typo in the fixture purpose would make every test skip the tools."""
    assert UPDATE_PAT_PURPOSE in DELEGATED_PURPOSES
