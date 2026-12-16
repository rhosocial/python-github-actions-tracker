# tests/adapters/test_delegated_page_static.py
"""Presentation of the delegated confirmation page, checked without a flow.

Layout and wording are properties of a template plus a stylesheet, so they are
asserted by rendering the template and reading the CSS -- no login, no database,
no browser. The end-to-end walk (issue a link, sign in, redeem it) belongs to
the integration tests.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from rhosocial.github_actions_tracker.agentplane_app import (
    WEB_STATIC_DIR,
    _expiry_label,
    _web_environment,
)


def _render() -> str:
    return _web_environment("zh_CN").get_template("delegated_view.html").render(
        purpose="update_pat",
        expires_at="2026-12-16 12:48 UTC",
        fields={"credential_name": "alice-pat"},
        reason_labels=[("pat_compromised", "令牌可能已泄露")],
        form_path="/auth/delegated/abc",
        csrf_field="csrf_token",
        csrf_token="token",
        locale="zh_CN",
        next_path="/",
        static_prefix="",
    )


def test_the_token_field_and_confirm_button_share_one_spaced_form() -> None:
    html = _render()

    form = html[html.index("<form") : html.index("</form>")]

    assert 'class="stack"' in form
    assert 'name="token"' in form
    assert "确认" in form
    # Both live in the same form, and the card keeps its own rhythm around it.
    assert html.index('class="card card--narrow"') < html.index("<form")
    assert html.count('class="stack"') >= 2


def test_the_page_shows_the_service_label_next_to_its_code() -> None:
    html = _render()

    assert "pat_compromised" in html
    assert "令牌可能已泄露" in html
    # The field name is translated too; a raw column name would leak the schema.
    assert "凭据名称" in html
    assert "alice-pat" in html


def test_the_classes_the_template_relies_on_exist_in_the_stylesheet() -> None:
    css = (WEB_STATIC_DIR / "app.css").read_text(encoding="utf-8")

    for selector in (".card--narrow", ".stack {", ".field {", ".form-actions {"):
        assert selector in css


def test_the_expiry_is_written_in_utc_not_as_a_raw_iso_string() -> None:
    shanghai = datetime(2026, 12, 16, 12, 48, tzinfo=timezone(timedelta(hours=8)))

    assert _expiry_label(shanghai) == "2026-12-16 04:48 UTC"
    assert _expiry_label(None) == ""
