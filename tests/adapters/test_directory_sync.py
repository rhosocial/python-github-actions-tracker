# tests/adapters/test_directory_sync.py
"""The user-app -> tracker local directory sync endpoint."""

from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient
from rhosocial.agentplane.security.delegated.store.async_ import (
    AsyncInMemoryDelegatedLinkStore,
)

from rhosocial.github_actions_tracker.agentplane_app import build_delegated_web_app


class _Directory:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def set_disabled(self, issuer, subject, *, disabled, reason=None):
        self.calls.append((issuer, subject, disabled, reason))
        return SimpleNamespace(id=7, is_disabled=disabled)


def _app(token: str = "sync-secret", directory=None):
    container = SimpleNamespace(directory=directory or _Directory())
    return build_delegated_web_app(
        container,
        store=AsyncInMemoryDelegatedLinkStore(usages=()),
        directory_sync_token=token,
    )


def test_sync_requires_the_shared_token() -> None:
    directory = _Directory()
    with TestClient(_app(directory=directory)) as client:
        response = client.post(
            "/internal/users/status",
            json={"issuer": "https://issuer", "subject": "alice", "disabled": True},
        )

    assert response.status_code == 403
    assert directory.calls == []


def test_sync_disables_and_enables_the_local_row() -> None:
    directory = _Directory()
    with TestClient(_app(directory=directory)) as client:
        disabled = client.post(
            "/internal/users/status",
            headers={"x-directory-token": "sync-secret"},
            json={
                "issuer": "https://issuer",
                "subject": "alice",
                "disabled": True,
                "reason": "offboarding",
            },
        )
        enabled = client.post(
            "/internal/users/status",
            headers={"x-directory-token": "sync-secret"},
            json={"issuer": "https://issuer", "subject": "alice", "disabled": False},
        )

    assert disabled.status_code == 200
    assert disabled.json() == {"id": 7, "disabled": True}
    assert enabled.status_code == 200
    assert directory.calls == [
        ("https://issuer", "alice", True, "offboarding"),
        ("https://issuer", "alice", False, None),
    ]


def test_sync_rejects_a_malformed_payload() -> None:
    with TestClient(_app()) as client:
        response = client.post(
            "/internal/users/status",
            headers={"x-directory-token": "sync-secret"},
            json={"issuer": "https://issuer", "subject": "", "disabled": True},
        )

    assert response.status_code == 400
