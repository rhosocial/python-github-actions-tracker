# tests/adapters/test_rest_request_repr.py
"""A REST request model never prints the credential it carries."""

from __future__ import annotations

from rhosocial.github_actions_tracker.adapters.rest.schemas.requests import (
    AddTokenRequest,
    RotateTokenRequest,
)


def test_add_token_request_repr_hides_the_token() -> None:
    request = AddTokenRequest(name="work", token="ghp_add_secret")

    assert "ghp_add_secret" not in repr(request)


def test_rotate_token_request_repr_hides_the_token() -> None:
    request = RotateTokenRequest(token="ghp_rotate_secret")

    assert "ghp_rotate_secret" not in repr(request)
