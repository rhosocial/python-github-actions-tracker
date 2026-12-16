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
    return (
        _web_environment("zh_CN")
        .get_template("delegated_view.html")
        .render(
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
    )


def test_the_token_field_and_confirm_button_share_one_spaced_form() -> None:
    html = _render()

    form = html[html.index("<form") : html.index("</form>")]

    assert 'class="stack"' in form
    assert 'name="token"' in form
    assert "同意" in form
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


# --- in-place confirmation ----------------------------------------------------


def _render_manage() -> str:
    return (
        _web_environment("en")
        .get_template("manage_repos.html")
        .render(
            purpose="manage_repos",
            expires_at="2026-12-16 12:48 UTC",
            reason_labels=[],
            form_path="/auth/delegated/abc",
            csrf_field="csrf_token",
            csrf_token="token",
            locale="en",
            next_path="/",
            static_prefix="",
            registered=["alice/one"],
            repository_prefill="",
        )
    )


def test_the_confirmation_page_answers_without_leaving_the_page() -> None:
    html = _render()

    # The form keeps its action for the no-JS fallback and is claimed by the
    # script; the answer appears in the slot under it.
    assert 'method="post" action="/auth/delegated/abc"' in html
    assert "data-delegated-form" in html
    assert "data-delegated-status" in html
    assert "data-delegated-result" in html
    assert 'name="csrf_token" value="token"' in html
    assert 'src="/static/delegated.js"' in html
    # A reader without JavaScript is told what changes, and can still submit.
    assert "<noscript>" in html
    assert "启用 JavaScript" in html  # the zh catalogue served this render
    # Navigation after a submit lives in the script, not in the markup.
    assert "location.assign" in html  # only the language switcher in the top bar
    assert "data.redirect" not in html


def test_the_repository_page_answers_each_form_in_place() -> None:
    html = _render_manage()

    assert html.count("data-delegated-form") == 2
    assert html.count("data-delegated-status") == 2
    assert "<noscript>" in html
    # Every form still carries the CSRF field it posts.
    assert html.count('name="csrf_token" value="token"') == 2


def test_the_script_submits_with_fetch_and_never_reloads() -> None:
    script = (WEB_STATIC_DIR / "delegated.js").read_text(encoding="utf-8")

    assert 'method: "POST"' in script
    assert '"Accept": "application/json"' in script
    assert '"X-Requested-With": "XMLHttpRequest"' in script
    assert "new FormData(form)" in script
    assert "event.preventDefault()" in script
    assert "event.submitter" in script  # the decision button's name/value
    # The only navigation the page performs is the server's step-up redirect.
    assert script.count("location.assign") == 1
    assert "window.location.assign(data.redirect)" in script
    assert "location.reload" not in script
    assert "location.href" not in script
    # A failed execution is terminal too: its form must not be resubmitted.
    terminal = script.split("var TERMINAL =", 1)[1].split(";", 1)[0]
    assert '"failed"' in terminal


def test_the_stylesheet_styles_the_inline_status() -> None:
    css = (WEB_STATIC_DIR / "app.css").read_text(encoding="utf-8")

    for selector in (".form-status {", '.form-status[data-kind="ok"]', "button[disabled]"):
        assert selector in css


def _render_in(locale: str) -> str:
    return (
        _web_environment(locale)
        .get_template("delegated_view.html")
        .render(
            purpose="update_pat",
            expires_at="2026-12-16 12:48 UTC",
            fields={"credential_name": "alice-pat"},
            reason_labels=[],
            form_path="/auth/delegated/abc",
            csrf_field="csrf_token",
            csrf_token="token",
            locale=locale,
            next_path="/",
            static_prefix="",
        )
    )


def test_the_new_copy_ships_in_all_six_interface_languages() -> None:
    expected = {
        "en": "JavaScript is disabled.",
        "zh_CN": "JavaScript 已禁用",
        "ar": "JavaScript معطّل",
        "fr": "JavaScript est désactivé",
        "ru": "JavaScript отключён",
        "es": "JavaScript está desactivado",
    }
    for locale, text in expected.items():
        assert text in _render_in(locale), locale


def test_the_arabic_confirmation_page_is_right_to_left() -> None:
    html = _render_in("ar")

    assert 'dir="rtl"' in html
    assert 'dir="ltr"' not in html
