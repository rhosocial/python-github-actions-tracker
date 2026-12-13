# tests/adapters/test_agentplane_contract.py
"""The migrated surfaces obey the framework's distributed guards.

These are the same primitives an application opts into: typed action I/O and
model-owned validation (fat model, thin controller).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from agentplane_support import fake_rest_container
from rhosocial.agentplane.guard import (
    assert_action_specs,
    assert_typed_action_io,
    assert_validation_lives_in_models,
)

from rhosocial.github_actions_tracker.adapters.mcp.scopes import SCOPES
from rhosocial.github_actions_tracker.agentplane_app import (
    build_application,
    build_rest_application,
)

PACKAGE = Path(__file__).resolve().parents[2] / "src" / "rhosocial" / "github_actions_tracker"


def _rest_specs():
    application = build_rest_application(fake_rest_container(), scopes=SCOPES)
    return [mounted.spec for mounted in application.actions]


def _mcp_specs():
    application = build_application(SimpleNamespace())
    return [mounted.spec for mounted in application.actions]


def test_rest_specs_are_typed_and_collision_free() -> None:
    specs = _rest_specs()
    assert_action_specs(specs)
    assert_typed_action_io(specs)


def test_mcp_specs_are_typed_and_collision_free() -> None:
    specs = _mcp_specs()
    assert_action_specs(specs)
    assert_typed_action_io(specs)


def test_validation_lives_in_models() -> None:
    assert_validation_lives_in_models(PACKAGE)
