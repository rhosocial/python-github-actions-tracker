# tests/adapters/test_capture_surfaces.py
"""The capture queue on its three surfaces: MCP, REST and Web.

They share the Pydantic view models, so this file asserts the sharing
*because* the alternative is three hand-written projections of one queue that
drift apart. The same fake queue answers all three, and each surface's output
must carry exactly the model's fields -- and none of the things a queue row
must never carry (log text, a token).
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from rhosocial.agentplane import ActionContext, Principal

from rhosocial.github_actions_tracker.adapters.mcp.tools.status import _capture_payload
from rhosocial.github_actions_tracker.adapters.rest.routes import capture as capture_routes
from rhosocial.github_actions_tracker.adapters.web.capture import build_capture_web_app
from rhosocial.github_actions_tracker.agentplane_app import build_application
from rhosocial.github_actions_tracker.views import (
    CaptureJobView,
    CaptureQueuePage,
    CaptureQueueSummary,
)

#: Values a queue row could plausibly hold. If one of these ever appears in a
#: view, the queue has started carrying data it exists to avoid.
FORBIDDEN = {"log_content", "content", "body", "text", "token", "secret", "credential"}


def _job(**overrides: object) -> CaptureJobView:
    values: dict[str, object] = {
        "id": 7,
        "kind": "job_log",
        "run_id": 900_500,
        "job_id": 700_500,
        "repository_id": 3,
        "state": "failed",
        "attempts": 2,
        "last_reason": "archive_unavailable",
        "lease_owner": "node-a:12:abcd",
    }
    values.update(overrides)
    return CaptureJobView(**values)  # type: ignore[arg-type]


class _Queue:
    """The one queue every surface reads, with the two admin actions recorded."""

    def __init__(self, summary: CaptureQueueSummary, job: CaptureJobView) -> None:
        self._summary = summary
        self._job = job
        self.calls: list[tuple[str, int]] = []

    async def summary(self) -> CaptureQueueSummary:
        return self._summary

    async def page(
        self, *, state: str | None = None, limit: int = 50, offset: int = 0
    ) -> CaptureQueuePage:
        return CaptureQueuePage(items=[self._job], total=1, limit=limit, offset=offset, state=state)

    async def requeue(self, job_id: int) -> bool:
        self.calls.append(("requeue", job_id))
        return True

    async def drop(self, job_id: int) -> bool:
        self.calls.append(("drop", job_id))
        return True


def _summary(**overrides: object) -> CaptureQueueSummary:
    values: dict[str, object] = {
        "total": 3,
        "pending": 1,
        "leased": 1,
        "failed": 1,
        "terminal_reasons": {"archive_unavailable": 2},
    }
    values.update(overrides)
    return CaptureQueueSummary(**values)  # type: ignore[arg-type]


# -- MCP ----------------------------------------------------------------------


def _mcp_payload(queue: _Queue) -> dict:
    container = SimpleNamespace(capture_queue=queue)
    return asyncio.run(_capture_payload(container))  # type: ignore[arg-type]


def test_mcp_status_capture_is_the_summary_model() -> None:
    payload = _mcp_payload(_Queue(_summary(), _job()))

    assert set(payload) == set(CaptureQueueSummary.model_fields)


def test_mcp_status_capture_hints_when_rows_were_dropped() -> None:
    payload = _mcp_payload(_Queue(_summary(dropped=2), _job()))

    assert payload["dropped"] == 2
    assert "get_job(refresh_logs=true)" in payload["hint"]


def test_mcp_capture_status_tool_reads_the_same_queue() -> None:
    queue = _Queue(_summary(), _job())
    application = build_application(SimpleNamespace(capture_queue=queue))
    ctx = ActionContext(
        identity=Principal("operator", frozenset({"ghat.status:read"})),
        input=_capture_status_input(),
    )

    payload = asyncio.run(application.dispatch("capture_status", ctx))

    assert payload["summary"] == _summary().model_dump(mode="json")
    assert payload["jobs"]["items"][0]["id"] == 7
    assert payload["hint"] is None


def _capture_status_input():
    from rhosocial.github_actions_tracker.agentplane_app import CaptureStatusInput

    return CaptureStatusInput.from_protocol_data({"state": "failed", "limit": 10})


# -- REST ---------------------------------------------------------------------


def _rest_client(queue: _Queue) -> TestClient:
    app = FastAPI()
    app.include_router(capture_routes.router, prefix="/api/v1")
    app.state.container = SimpleNamespace(capture_queue=queue)
    return TestClient(app)


def test_rest_queue_is_the_page_model() -> None:
    queue = _Queue(_summary(), _job())
    with _rest_client(queue) as client:
        response = client.get("/api/v1/capture/queue", params={"state": "failed"})

    assert response.status_code == 200
    body = response.json()
    assert set(body) == set(CaptureQueuePage.model_fields)
    assert set(body["items"][0]) == set(CaptureJobView.model_fields)
    assert body["state"] == "failed"


def test_rest_management_actions_reach_the_queue() -> None:
    queue = _Queue(_summary(), _job())
    with _rest_client(queue) as client:
        requeue = client.post("/api/v1/capture/queue/7/requeue")
        drop = client.post("/api/v1/capture/queue/7/drop")

    assert (requeue.status_code, drop.status_code) == (204, 204)
    assert queue.calls == [("requeue", 7), ("drop", 7)]


def test_rest_refuses_an_unknown_state() -> None:
    with _rest_client(_Queue(_summary(), _job())) as client:
        response = client.get("/api/v1/capture/queue", params={"state": "exploded"})

    assert response.status_code == 422


# -- Web ----------------------------------------------------------------------


def test_web_page_renders_the_same_fields_and_acts_with_csrf() -> None:
    queue = _Queue(_summary(), _job())
    app = build_capture_web_app(SimpleNamespace(capture_queue=queue), authorize=lambda _: True)

    with TestClient(app) as client:
        page = client.get("/capture")
        token = page.text.split('name="csrf_token" value="')[1].split('"')[0]
        dropped = client.post("/capture/7/drop", data={"csrf_token": token})

    assert page.status_code == 200
    for value in ("node-a:12:abcd", "archive_unavailable", "900_500"):
        assert value.replace("_", "") in page.text.replace("_", "")
    assert dropped.status_code in (200, 303)
    assert queue.calls == [("drop", 7)]


def test_web_page_refuses_a_post_without_the_csrf_token() -> None:
    queue = _Queue(_summary(), _job())
    app = build_capture_web_app(SimpleNamespace(capture_queue=queue), authorize=lambda _: True)

    with TestClient(app) as client:
        client.get("/capture")  # sets the cookie
        response = client.post("/capture/7/drop", data={"csrf_token": "forged"})

    assert response.status_code == 403
    assert queue.calls == []


def test_web_page_defaults_to_denying_everyone() -> None:
    app = build_capture_web_app(SimpleNamespace(capture_queue=_Queue(_summary(), _job())))

    with TestClient(app) as client:
        response = client.get("/capture")

    assert response.status_code == 403
