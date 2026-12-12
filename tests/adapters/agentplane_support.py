# tests/adapters/agentplane_support.py
"""Shared fakes for the agentplane migration slices.

One complete fake container, so adding a route group to ``build_rest_application``
does not force every older test to grow another attribute.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

API_KEY = "test-api-key"


class AcceptingAuthorization:
    """The tracker's static-key check, accepting exactly ``API_KEY``."""

    def verify_bearer(self, token: str) -> bool:
        return token == API_KEY


def fake_rest_container(**overrides: Any) -> SimpleNamespace:
    """A container with every service the migrated REST app binds.

    Overrides replace individual attributes, so a test names only what it fakes.
    """
    services: dict[str, Any] = {
        "query": SimpleNamespace(),
        "workflow": SimpleNamespace(),
        "token": SimpleNamespace(),
        "repository": SimpleNamespace(),
        "trigger": SimpleNamespace(),
        "authorization": AcceptingAuthorization(),
    }
    services.update(overrides)
    return SimpleNamespace(**services)


__all__ = ["API_KEY", "AcceptingAuthorization", "fake_rest_container"]
