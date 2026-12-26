# tests/adapters/test_permissions_page_static.py
"""The permission declaration, checked against the tables it must mirror.

Two properties matter and neither needs a browser: every scope the service
defines is declared exactly once, and every tool is gated by a declared scope.
Rendering the page then proves the declaration reaches a person.
"""

from __future__ import annotations

from rhosocial.github_actions_tracker.adapters.mcp.catalog import (
    INTERNAL_SCOPES,
    declarations,
)
from rhosocial.github_actions_tracker.adapters.mcp.scopes import SCOPES, TOOL_SCOPES
from rhosocial.github_actions_tracker.adapters.web.i18n import translations
from rhosocial.github_actions_tracker.adapters.web.self_service import _environment


def test_every_scope_is_declared_exactly_once() -> None:
    declared = [item.scope for item in declarations()]
    assert len(declared) == len(set(declared))
    assert set(declared) == set(SCOPES) - INTERNAL_SCOPES


def test_every_tool_is_gated_by_a_declared_scope() -> None:
    declared = {item.scope for item in declarations()}
    assert set(TOOL_SCOPES.values()) <= declared | INTERNAL_SCOPES
    for item in declarations():
        assert item.enforced_on or item.surfaces, f"{item.scope} gates nothing"


def test_the_page_names_the_application_its_risks_and_its_tools() -> None:
    rows = [
        {
            "scope": item.scope,
            "label": item.scope,
            "allows": item.allows,
            "holder": item.holder,
            "risk": item.risk,
            "enforced": item.enforced_on,
            "surfaces": item.surfaces,
        }
        for item in declarations()
    ]
    page = (
        _environment("en")
        .get_template("permissions.html")
        .render(
            locale="en",
            gettext=translations("en").gettext,
            static_prefix="/admin/permissions",
            webui_base="/static/webui",
            locale_prefix="",
            home_url="/admin/permissions/",
            nav=[],
            rows=rows,
            application={
                "id": "ghat",
                "purpose": "Track CI and let a person act once.",
                "base": "https://tracker.example",
                "scopes": len(SCOPES),
            },
            related={"Issuer": "https://id.example/realms/main"},
            other_apps=None,
        )
    )
    assert "ghat.tasks:write" in page
    assert "task_request" in page
    assert "https://id.example/realms/main" in page
    assert "Not enumerated by this application" in page
    # The declaration never leaks a credential-shaped value.
    assert "Bearer" not in page


def test_the_arabic_page_declares_right_to_left() -> None:
    rows = []
    page = (
        _environment("ar")
        .get_template("permissions.html")
        .render(
            locale="ar",
            gettext=translations("ar").gettext,
            static_prefix="/admin/permissions",
            webui_base="/static/webui",
            locale_prefix="",
            home_url="/admin/permissions/",
            nav=[],
            rows=rows,
            application={"id": "ghat", "purpose": "—", "base": "", "scopes": len(SCOPES)},
            related={},
            other_apps=None,
        )
    )
    assert 'dir="rtl"' in page
