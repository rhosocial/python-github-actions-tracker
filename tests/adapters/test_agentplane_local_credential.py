# tests/adapters/test_agentplane_local_credential.py
"""The standalone credential through the agentplane REST slice.

The migrated REST slice verifies an opaque local token with the process's one
standalone identity. There is no anonymous path: a request with no credential
is a 401, exactly as on the real listener.
"""

from __future__ import annotations

from types import SimpleNamespace

from agentplane_support import LOCAL_TOKEN, AcceptingLocalIdentity
from fastapi import FastAPI
from fastapi.testclient import TestClient

from rhosocial.github_actions_tracker.adapters.mcp.scopes import SCOPES
from rhosocial.github_actions_tracker.agentplane_app import build_rest_application

PATH = "/api/v1/latest-run?repository=acme/demo"


class _Query:
    async def get_latest_run(self, **kwargs):
        return None


def _client(local=AcceptingLocalIdentity()) -> TestClient:  # noqa: ANN001
    container = SimpleNamespace(
        query=_Query(),
        workflow=SimpleNamespace(),
        token=SimpleNamespace(),
        repository=SimpleNamespace(),
        trigger=SimpleNamespace(),
        local_identity=local,
    )
    app = FastAPI()
    build_rest_application(container, scopes=SCOPES).mount_rest(app)
    return TestClient(app)


def test_no_credential_is_refused() -> None:
    response = _client().get(PATH)
    assert response.status_code == 401


def test_a_local_token_reaches_the_action() -> None:
    response = _client().get(PATH, headers={"Authorization": f"Bearer {LOCAL_TOKEN}"})
    assert response.status_code == 200
    assert response.json() is None


def test_an_unknown_token_is_refused() -> None:
    response = _client().get(PATH, headers={"Authorization": "Bearer not-issued"})
    assert response.status_code == 401
