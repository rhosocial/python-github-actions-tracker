# tests/cli/test_serve_selection.py
"""``serve`` names a set of listeners, not one: any of rest/web/mcp/webhook.

The listeners are separate applications, and a process may host any subset --
one for a small deployment, several when the addresses differ. The selection is
a pure expansion, so it is tested without starting anything.
"""

from __future__ import annotations

from rhosocial.github_actions_tracker.adapters.cli.commands.serve import (
    SERVICES,
    _selected,
)
from rhosocial.github_actions_tracker.adapters.cli.main import build_parser


def test_one_service_is_itself() -> None:
    assert _selected(["rest"]) == ("rest",)


def test_several_keep_the_declaration_order() -> None:
    """The order is the file's, not the argument's, so startup is predictable."""
    assert _selected(["webhook", "rest"]) == ("rest", "webhook")


def test_all_expands_to_every_listener() -> None:
    assert _selected(["all"]) == SERVICES
    assert set(SERVICES) == {"rest", "web", "mcp", "webhook"}


def test_repeats_collapse() -> None:
    assert _selected(["web", "web"]) == ("web",)


def test_the_parser_accepts_several_services() -> None:
    args = build_parser().parse_args(["serve", "rest", "web"])
    assert args.service == ["rest", "web"]
