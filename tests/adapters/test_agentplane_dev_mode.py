# tests/adapters/test_agentplane_dev_mode.py
"""G9: the empty-API-key development mode through the agentplane shell.

The legacy REST middleware let every caller in when no key was configured. The
migrated path keeps that, but explicitly: an anonymous principal is configured
only when the key is absent, and a configured key keeps the strict 401.
"""

from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from rhosocial.github_actions_tracker.adapters.mcp.scopes import SCOPES
from rhosocial.github_actions_tracker.agentplane_app import build_rest_application

PATH = "/api/v1/latest-run?repository=acme/demo"


class _DevAuthorization:
    """Empty key: every credential (including none) is allowed."""

    api_key_configured = False

    def verify_bearer(self, token: str) -> bool:
        return True


class _StrictAuthorization:
    api_key_configured = True

    def verify_bearer(self, token: str) -> bool:
        return token == "good-key"


class _Query:
    async def get_latest_run(self, **kwargs):
        return None


def _client(authorization) -> TestClient:  # noqa: ANN001
    container = SimpleNamespace(
        query=_Query(),
        workflow=SimpleNamespace(),
        token=SimpleNamespace(),
        repository=SimpleNamespace(),
        trigger=SimpleNamespace(),
        authorization=authorization,
    )
    app = FastAPI()
    build_rest_application(container, scopes=SCOPES).mount_rest(app)
    return TestClient(app)


def test_no_key_serves_anonymous() -> None:
    response = _client(_DevAuthorization()).get(PATH)
    assert response.status_code == 200
    assert response.json() is None


def test_a_configured_key_still_requires_it() -> None:
    response = _client(_StrictAuthorization()).get(PATH)
    assert response.status_code == 401

    ok = _client(_StrictAuthorization()).get(PATH, headers={"Authorization": "Bearer good-key"})
    assert ok.status_code == 200
