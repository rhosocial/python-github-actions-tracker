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
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from rhosocial.agentplane import ActionContext, Principal

from rhosocial.github_actions_tracker.adapters.cli.commands.serve import _web_admin_check
from rhosocial.github_actions_tracker.adapters.mcp.scopes import ADMIN_SCOPE
from rhosocial.github_actions_tracker.adapters.mcp.tools.status import _capture_payload
from rhosocial.github_actions_tracker.adapters.rest.routes import capture as capture_routes
from rhosocial.github_actions_tracker.adapters.web.app import create_web_app
from rhosocial.github_actions_tracker.adapters.web.capture import build_capture_web_app
from rhosocial.github_actions_tracker.adapters.web.security import SecurityHeaders
from rhosocial.github_actions_tracker.agentplane_app import (
    build_application,
)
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
        static = client.get("/static/app.css")

    assert page.status_code == 200
    assert "/static/app.css" in page.text
    assert "<footer" in page.text
    assert static.status_code == 200
    assert "--accent" in static.text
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
    assert "capture.csrf_invalid" in response.text
    assert queue.calls == []


def test_the_capture_page_states_every_instant_with_its_zone() -> None:
    at = datetime(2026, 12, 17, 9, 30, tzinfo=timezone.utc)
    queue = _Queue(_summary(oldest_pending_at=at), _job(created_at=at, finished_at=at))
    app = build_capture_web_app(SimpleNamespace(capture_queue=queue), authorize=lambda _: True)

    with TestClient(app) as client:
        html = client.get("/capture").text

    # The same contract as the delegated pages: a machine-readable UTC instant
    # and a fallback that names the zone.
    expected = '<time datetime="2026-12-17T09:30:00+00:00">2026-12-17 09:30 UTC</time>'
    # The oldest wait, the row's creation and its finish: every instant on the
    # page uses the same contract, so none of them is left as a raw stamp.
    assert html.count(expected) == 3
    # And the client half is loaded so a browser can show the reader's zone.
    assert 'src="/static/time_local.js"' in html


def test_web_page_defaults_to_denying_everyone() -> None:
    app = build_capture_web_app(SimpleNamespace(capture_queue=_Queue(_summary(), _job())))

    with TestClient(app) as client:
        response = client.get("/capture")

    assert response.status_code == 403
    assert "capture.forbidden" in response.text


def test_the_capture_page_states_its_response_policy() -> None:
    app = build_capture_web_app(
        SimpleNamespace(capture_queue=_Queue(_summary(), _job())), authorize=lambda _: True
    )

    with TestClient(app) as client:
        response = client.get("/capture")

    assert response.status_code == 200
    assert response.headers["content-security-policy"] == SecurityHeaders.CSP


# -- Web deployment shape: probes and admin authorization ---------------------


class _WebContainer(SimpleNamespace):
    """The web listener's container: a fake queue plus a readiness report."""

    async def readiness(self, surface: str = "web") -> dict:
        assert surface == "web"
        return {"ready": True, "checks": {"database": "ok"}}


class _Identity:
    def __init__(self, principal: Principal | None) -> None:
        self._principal = principal

    async def __call__(self, request: object) -> Principal | None:
        return self._principal


class _ExplodingIdentity:
    async def __call__(self, request: object) -> Principal | None:
        raise AssertionError("a probe must not resolve a browser session")


def _console_app(principal: Principal | None):
    return create_web_app(
        _WebContainer(capture_queue=_Queue(_summary(), _job())),
        store=SimpleNamespace(),
        identity_resolver=_Identity(principal),
        authorize=_web_admin_check(),
    )


def test_web_console_admits_a_service_admin_realm_role() -> None:
    role_principal = Principal(
        "carol",
        frozenset(),
        claims={"realm_access": {"roles": ["service-admin"]}},
    )
    with TestClient(_console_app(role_principal)) as client:
        allowed = client.get("/admin/capture")

    assert allowed.status_code == 200


def test_web_console_admits_the_admin_scope_and_refuses_everyone_else() -> None:
    with TestClient(_console_app(Principal("alice", frozenset({ADMIN_SCOPE})))) as client:
        allowed = client.get("/admin/capture")

    with TestClient(_console_app(Principal("bob", frozenset()))) as client:
        refused = client.get("/admin/capture")

    assert allowed.status_code == 200
    assert refused.status_code == 403


def test_web_probes_answer_without_a_session() -> None:
    app = create_web_app(
        _WebContainer(),
        store=SimpleNamespace(),
        identity_resolver=_ExplodingIdentity(),
    )

    with TestClient(app) as client:
        live = client.get("/livez")
        ready = client.get("/readyz")

    assert live.status_code == 200
    assert live.json()["status"] == "alive"
    assert ready.status_code == 200
    assert ready.json()["checks"]["database"] == "ok"


def _csrf(html: str) -> str:
    return html.split('name="csrf_token" value="')[1].split('"')[0]


def test_web_page_reuses_the_csrf_cookie_across_tabs() -> None:
    app = build_capture_web_app(
        SimpleNamespace(capture_queue=_Queue(_summary(), _job())), authorize=lambda _: True
    )

    with TestClient(app) as client:
        first = _csrf(client.get("/capture").text)
        second = _csrf(client.get("/capture").text)

    assert first == second


def test_web_page_escapes_a_hostile_reason() -> None:
    hostile = "<script>alert('x')</script>"
    queue = _Queue(_summary(terminal_reasons={hostile: 1}), _job(last_reason=hostile))
    app = build_capture_web_app(SimpleNamespace(capture_queue=queue), authorize=lambda _: True)

    with TestClient(app) as client:
        page = client.get("/capture")

    assert page.status_code == 200
    assert "&lt;script&gt;" in page.text
    assert hostile not in page.text


def test_web_page_renders_chinese_from_the_cookie() -> None:
    app = build_capture_web_app(
        SimpleNamespace(capture_queue=_Queue(_summary(), _job())), authorize=lambda _: True
    )

    with TestClient(app) as client:
        page = client.get("/capture", cookies={"RHOSOCIAL_LOCALE": "zh_CN"})

    assert page.status_code == 200
    assert "捕获队列" in page.text
    assert 'lang="zh-CN"' in page.text


def test_web_page_accepts_language_and_switches_it() -> None:
    app = build_capture_web_app(
        SimpleNamespace(capture_queue=_Queue(_summary(), _job())), authorize=lambda _: True
    )

    with TestClient(app) as client:
        page = client.get("/capture", headers={"Accept-Language": "zh-CN,zh;q=0.9"})
        switched = client.get("/locale/zh_CN?next=/capture", follow_redirects=False)
        unsafe = client.get("/locale/en?next=//evil.example", follow_redirects=False)

    assert "捕获队列" in page.text
    assert switched.status_code == 303
    assert switched.headers["location"] == "/capture"
    assert unsafe.headers["location"] == "/"


class _DisabledDirectory:
    async def resolve(self, issuer: str, subject: str):
        from types import SimpleNamespace

        return SimpleNamespace(is_disabled=True)


def test_a_disabled_local_user_is_refused_even_with_a_valid_session() -> None:
    container = _WebContainer(
        capture_queue=_Queue(_summary(), _job()),
        directory=_DisabledDirectory(),
    )
    app = create_web_app(
        container,
        store=SimpleNamespace(),
        identity_resolver=_Identity(
            Principal(
                "alice",
                frozenset({ADMIN_SCOPE}),
                claims={"iss": "https://issuer.example", "sub": "alice"},
            )
        ),
        authorize=_web_admin_check(),
    )
    with TestClient(app) as client:
        response = client.get("/admin/capture")

    assert response.status_code == 403


def _admin_principal() -> Principal:
    return Principal(
        "alice",
        frozenset({ADMIN_SCOPE}),
        claims={"iss": "https://issuer.example", "sub": "alice"},
    )


@pytest.mark.parametrize("path", ["/admin/tasks", "/admin/manage", "/admin/permissions"])
def test_a_mount_without_its_trailing_slash_redirects(path: str) -> None:
    """A page group is reachable at its name, with or without the slash."""
    app = _console_app(_admin_principal())
    with TestClient(app) as client:
        response = client.get(path, follow_redirects=False)

    assert response.status_code == 307
    assert response.headers["location"].endswith(path + "/"), response.headers


def test_the_admin_root_points_at_the_queue() -> None:
    """`/admin/` has no content of its own: it names the one page here."""
    app = _console_app(_admin_principal())
    with TestClient(app) as client:
        response = client.get("/admin/", follow_redirects=False)

    assert response.status_code == 307
    assert response.headers["location"].endswith("/admin/capture"), response.headers
