# tests/adapters/test_agentplane_webhook.py
"""A1.3 slice 5: webhook admission through the agentplane HMAC seam.

The framework owns the order (verify before the action, no DB in the verifier);
the tracker owns the decision. This pins the adapter: the repository is read
from the body only to pick the secret, the authorization service decides, and a
refused delivery never reaches the action.
"""

from __future__ import annotations

import asyncio
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient
from rhosocial.agentplane import (
    AccessConfig,
    ActionContext,
    ActionSpec,
    AsyncApplication,
    AsyncMountedAction,
    Principal,
    RestBinding,
)
from rhosocial.agentplane.action.async_ import AsyncAction
from rhosocial.agentplane.core.container.async_ import AsyncContainer
from rhosocial.agentplane.features.async_.access import AsyncAccessFeature
from rhosocial.agentplane.surfaces.async_ import AsyncSurface

from rhosocial.github_actions_tracker.agentplane_app import (
    TrackerWebhookVerifier,
    build_webhook_application,
)
from rhosocial.github_actions_tracker.agentplane_scopes import WEBHOOK_SCOPE
from rhosocial.github_actions_tracker.authorization.snapshot import (
    WebhookDecision,
    WebhookVerdict,
)

PAYLOAD = b'{"repository": {"full_name": "acme/demo"}, "action": "completed"}'
CALLS: list[dict] = []


class _Authorization:
    def __init__(self, verdict: WebhookVerdict) -> None:
        self._verdict = verdict
        self.seen: list[tuple[str, bytes, str]] = []

    async def verify_webhook(self, repository: str, payload: bytes, signature: str):
        self.seen.append((repository, payload, signature))
        return self._verdict


def _verify(auth: _Authorization, signature: str = "sha256=ok") -> Principal | None:
    verifier = TrackerWebhookVerifier(auth)
    return asyncio.run(verifier.verify(payload=PAYLOAD, signature=signature, headers={}))


def test_accepted_delivery_becomes_a_principal() -> None:
    auth = _Authorization(WebhookVerdict(WebhookDecision.OK, repository="acme/demo"))
    principal = _verify(auth)
    assert principal == Principal("webhook:acme/demo", frozenset({WEBHOOK_SCOPE}))
    assert auth.seen == [("acme/demo", PAYLOAD, "sha256=ok")]


def test_refused_delivery_is_none() -> None:
    auth = _Authorization(WebhookVerdict(WebhookDecision.BAD_SIGNATURE))
    assert _verify(auth, "sha256=bad") is None


def test_unreadable_body_still_asks_with_an_empty_repository() -> None:
    auth = _Authorization(WebhookVerdict(WebhookDecision.UNKNOWN_REPOSITORY))
    verifier = TrackerWebhookVerifier(auth)
    assert asyncio.run(verifier.verify(payload=b"not json", signature="x", headers={})) is None
    assert auth.seen == [("", b"not json", "x")]


class _Delivery(AsyncAction):
    async def run(self, ctx: ActionContext):
        CALLS.append(dict(ctx.input or {}))
        assert ctx.identity is not None
        assert ctx.identity.has_scope(WEBHOOK_SCOPE)
        return {"status": "processed"}


def _client(auth: _Authorization) -> TestClient:
    spec = ActionSpec(
        id="webhook.deliver",
        action=_Delivery(),
        track="async",
        scopes=frozenset({WEBHOOK_SCOPE}),
        credential="required",
        surfaces=frozenset({"rest"}),
        rest=RestBinding(path="/webhooks/github", method="POST"),
    )
    application = AsyncApplication(
        title="webhook",
        settings=None,
        container=AsyncContainer(),
        actions=(AsyncMountedAction(spec=spec, surface="webhook"),),
        surfaces={
            "webhook": AsyncSurface(
                "webhook",
                (
                    AsyncAccessFeature(
                        AccessConfig(
                            credential="hmac",
                            hmac_verifier=TrackerWebhookVerifier(auth),
                        )
                    ),
                ),
            )
        },
    )
    app = FastAPI()
    application.mount_rest(app)
    return TestClient(app)


def test_accepted_delivery_runs_the_action() -> None:
    CALLS.clear()
    auth = _Authorization(WebhookVerdict(WebhookDecision.OK, repository="acme/demo"))
    response = _client(auth).post(
        "/webhooks/github",
        content=PAYLOAD,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": "sha256=ok"},
    )
    assert response.status_code == 200
    assert CALLS == [json.loads(PAYLOAD)]


def test_refused_delivery_never_runs_the_action() -> None:
    CALLS.clear()
    auth = _Authorization(WebhookVerdict(WebhookDecision.BAD_SIGNATURE))
    response = _client(auth).post(
        "/webhooks/github",
        content=PAYLOAD,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": "sha256=bad"},
    )
    assert response.status_code == 401
    assert CALLS == []


# --- the real route, moved to the agentplane shell ---------------------------


class _WebhookService:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def process_webhook(
        self,
        *,
        event_type: str,
        payload: bytes,
        delivery_id: str = "",
        repository_full_name: str = "",
    ) -> dict:
        self.calls.append(
            {
                "event_type": event_type,
                "payload": payload,
                "delivery_id": delivery_id,
                "repository": repository_full_name,
            }
        )
        return {"handled": True, "reason": "ok"}


def _webhook_app(
    auth: _Authorization, *, limit: int | None = 1024
) -> tuple[TestClient, _WebhookService]:
    from types import SimpleNamespace

    service = _WebhookService()
    container = SimpleNamespace(
        webhook=service,
        settings=SimpleNamespace(
            auth=SimpleNamespace(
                webhook_max_body_bytes=limit,
                webhook_read_timeout_seconds=5.0,
            )
        ),
    )
    app = FastAPI()
    build_webhook_application(container, authorization=auth).mount_rest(app)
    return TestClient(app), service


def test_real_route_processes_a_verified_delivery() -> None:
    auth = _Authorization(WebhookVerdict(WebhookDecision.OK, repository="acme/demo"))
    client, service = _webhook_app(auth)
    response = client.post(
        "/webhooks/github",
        content=PAYLOAD,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": "sha256=ok",
            "X-GitHub-Event": "workflow_run",
            "X-GitHub-Delivery": "delivery-1",
        },
    )
    assert response.status_code == 200
    assert response.json() == {
        "status": "processed",
        "event": "workflow_run",
        "handled": True,
        "reason": "ok",
    }
    assert service.calls == [
        {
            "event_type": "workflow_run",
            "payload": PAYLOAD,
            "delivery_id": "delivery-1",
            "repository": "acme/demo",
        }
    ]


def test_real_route_refuses_a_bad_signature_before_the_controller() -> None:
    auth = _Authorization(WebhookVerdict(WebhookDecision.BAD_SIGNATURE))
    client, service = _webhook_app(auth)
    response = client.post(
        "/webhooks/github",
        content=PAYLOAD,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": "sha256=bad"},
    )
    assert response.status_code == 401
    assert service.calls == []


def test_real_route_reports_unavailable_snapshot_as_503() -> None:
    auth = _Authorization(WebhookVerdict(WebhookDecision.UNAVAILABLE))
    client, service = _webhook_app(auth)
    response = client.post(
        "/webhooks/github",
        content=PAYLOAD,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": "sha256=ok"},
    )
    assert response.status_code == 503
    assert service.calls == []


def test_real_route_refuses_an_oversized_body() -> None:
    auth = _Authorization(WebhookVerdict(WebhookDecision.OK, repository="acme/demo"))
    client, service = _webhook_app(auth, limit=64)
    response = client.post(
        "/webhooks/github",
        content=b"x" * 128,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": "sha256=ok"},
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "payload_too_large"
    assert service.calls == []


def test_create_app_serves_the_agentplane_webhook_route() -> None:
    """The real app registers the shell route from the lifespan (cutover proof)."""
    from types import SimpleNamespace

    from rhosocial.github_actions_tracker.adapters.rest.app import create_app

    service = _WebhookService()
    auth = _Authorization(WebhookVerdict(WebhookDecision.OK, repository="acme/demo"))
    container = SimpleNamespace(
        webhook=service,
        authorization=auth,
        database=None,
        settings=SimpleNamespace(
            auth=SimpleNamespace(
                webhook_max_body_bytes=1024,
                webhook_read_timeout_seconds=5.0,
            )
        ),
    )
    app = create_app(container)
    with TestClient(app) as client:
        response = client.post(
            "/webhooks/github",
            content=PAYLOAD,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": "sha256=ok",
                "X-GitHub-Event": "workflow_run",
            },
        )
    assert response.status_code == 200
    assert response.json()["status"] == "processed"
    assert service.calls and service.calls[0]["payload"] == PAYLOAD
