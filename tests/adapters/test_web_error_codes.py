# tests/adapters/test_web_error_codes.py
"""Every error code a page names is declared, and shows its own page.

A page that passes a code the catalogue does not know falls through to the
internal-error page: status 500, a bare reference number, and no explanation.
That is how a plain "you may not open this page" turned into an opaque 500 in
the walk-through, so the coverage is asserted here.
"""

from __future__ import annotations

import re
from pathlib import Path

from rhosocial.github_actions_tracker.adapters.web.errors import (
    ERROR_SPECS,
    resolve_error,
)

WEB = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "rhosocial"
    / "github_actions_tracker"
    / "adapters"
    / "web"
)

#: ``pages.error(request, "code", ...)`` and ``self.error(request, "code", ...)``.
NAMED_CODE = re.compile('error\\(request, "([a-z_.]+)"')


def named_codes() -> set[str]:
    """Every literal error code the web pages name."""
    codes: set[str] = set()
    for path in WEB.rglob("*.py"):
        codes.update(NAMED_CODE.findall(path.read_text(encoding="utf-8")))
    return codes


def test_every_error_code_a_page_names_is_declared() -> None:
    codes = named_codes()
    assert codes, "the scan found no error code at all"
    undeclared = sorted(codes - set(ERROR_SPECS))
    assert undeclared == [], f"undeclared error codes: {undeclared}"


def test_a_denial_is_a_403_with_its_own_message() -> None:
    status, title, message, _values = resolve_error("forbidden", lambda text: text)

    assert status == 403
    assert title == "Forbidden"
    assert "do not have access" in message


def test_the_internal_error_keeps_a_reference_for_unknown_codes() -> None:
    status, _title, message, values = resolve_error("not.a.code", lambda text: text)

    assert status == 500
    assert "Reference" in message
    assert values["request_id"]
