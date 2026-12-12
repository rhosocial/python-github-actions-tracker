# tests/adapters/test_agentplane_probes.py
"""A1.3 slice 2: the tracker's readiness report through the agentplane probe.

``Container.readiness(surface=...)`` owns the tracker's health vocabulary
(``ready`` + ``checks`` + per-surface auth cache). The framework probe must
preserve that body verbatim and only derive the HTTP status.
"""

from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from rhosocial.agentplane import AsyncApplication
from rhosocial.agentplane.core.container.async_ import AsyncContainer


def _container(ready: bool, checks: dict) -> SimpleNamespace:
    async def readiness(surface: str = "rest") -> dict:
        return {"ready": ready, "status": "ok" if ready else "not_ready", "checks": checks}

    return SimpleNamespace(readiness=readiness)


def _client(container: SimpleNamespace) -> TestClient:
    application = AsyncApplication(
        title="tracker",
        settings=None,
        container=AsyncContainer(),
        actions=(),
        surfaces={},
    )
    app = FastAPI()
    application.mount_rest(app, readiness=container.readiness)
    return TestClient(app)


def test_not_ready_report_is_503_and_keeps_checks() -> None:
    client = _client(_container(False, {"database": "not configured"}))
    response = client.get("/readyz")
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "not_ready"
    assert body["checks"] == {"database": "not configured"}
    assert body["service"] == "tracker"


def test_ready_report_is_200() -> None:
    client = _client(_container(True, {"database": "ok", "auth_cache": "disabled"}))
    response = client.get("/readyz")
    assert response.status_code == 200
    assert response.json()["checks"] == {"database": "ok", "auth_cache": "disabled"}


def test_livez_does_not_call_readiness() -> None:
    calls: list[str] = []

    async def readiness(surface: str = "rest") -> dict:
        calls.append(surface)
        return {"ready": True, "checks": {}}

    client = _client(SimpleNamespace(readiness=readiness))
    assert client.get("/livez").status_code == 200
    assert calls == []
