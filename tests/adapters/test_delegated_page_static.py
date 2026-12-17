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
    confirmation_missing,
    window_answer_payload,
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


def _render_manage(
    *,
    registered: list[str] | None = None,
    window_mode: bool = False,
    note: str | None = None,
    locale: str = "en",
) -> str:
    return (
        _web_environment(locale)
        .get_template("manage_repos.html")
        .render(
            purpose="manage_repos",
            expires_at="2026-12-16 12:48 UTC",
            reason_labels=[],
            form_path="/auth/delegated/abc",
            csrf_field="csrf_token",
            csrf_token="token",
            locale=locale,
            next_path="/",
            static_prefix="",
            registered=["alice/one"] if registered is None else registered,
            repository_prefill="",
            window_mode=window_mode,
            note=note,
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


# --- the window page redraws its own list ------------------------------------


def test_the_window_page_renders_a_list_the_script_can_rewrite() -> None:
    html = _render_manage(window_mode=True)

    # One region, one list, one row per repository: the answer is applied to
    # these nodes, not to a second copy of the list.
    assert html.count("data-repo-region") == 1
    assert html.count("data-repo-list") == 1
    assert html.count("data-repo-item") == 1
    assert 'data-repo-name="alice/one"' in html
    # Two window forms: the row's removal and the registration form.
    assert html.count('data-window="yes"') == 2


def test_the_removal_answer_outlives_the_row_it_answered() -> None:
    html = _render_manage(window_mode=True)

    # The row is swapped out with the re-read list, so the answer to a removal
    # is written to a line that sits above the region and is never replaced.
    assert html.count("data-repo-status") == 1
    assert html.index("data-repo-status") < html.index("data-repo-region")
    start = html.rindex("<p", 0, html.index("data-repo-status"))
    end = html.index(">", html.index("data-repo-status"))
    line = html[start:end]
    assert 'role="status"' in line
    assert 'aria-live="polite"' in line
    assert "hidden" in line


def test_an_empty_list_offers_its_own_sentence_instead_of_a_bare_ul() -> None:
    html = _render_manage(registered=[], window_mode=True)

    assert "data-repo-item" not in html
    # The empty message lives in the same region, so a redraw swaps both.
    region = html[html.index("data-repo-region") :]
    assert 'class="empty" data-repo-empty>' in region
    assert "You have not registered any repository yet." in region


def test_a_non_empty_list_hides_the_empty_sentence() -> None:
    html = _render_manage(window_mode=True)

    assert "data-repo-empty hidden>" in html


def test_the_removal_asks_in_words_instead_of_naming_the_operation() -> None:
    html = _render_manage(window_mode=True)
    row = html[html.index('class="repo-item"') : html.index("</li>")]

    assert '<label class="check">' in row
    # The sentence says what ticking it does; "unregister" is a field value,
    # not something to show a person.
    assert "I confirm I want to remove access to this repository." in row
    assert 'name="confirm" value="yes" required' in row
    assert 'class="button button--danger button--small"' in row


def test_the_row_status_sits_in_the_row_form_as_a_live_region() -> None:
    html = _render_manage(window_mode=True)
    row = html[html.index('class="repo-item"') : html.index("</li>")]
    form = row[row.index("<form") :]

    assert 'role="status"' in form
    assert 'aria-live="polite"' in form
    assert 'aria-atomic="true"' in form
    assert "hidden" in form


def test_the_register_status_and_note_share_one_footer_row() -> None:
    html = _render_manage(window_mode=True, note="3 uses left")
    start = html.rindex("<form")
    form = html[start : html.index("</form>", start)]

    footer = form[form.index('class="form-footer"') :]
    # Both sentences follow the input row, so neither is placed beside the
    # button and neither disappears from a different spot.
    assert "data-delegated-status" in footer
    assert "data-delegated-remaining>3 uses left" in footer


def test_an_absent_note_is_not_rendered_as_an_empty_box() -> None:
    html = _render_manage(window_mode=True, note=None)

    assert "data-delegated-remaining hidden" in html


def test_the_window_layout_styles_exist() -> None:
    css = (WEB_STATIC_DIR / "app.css").read_text(encoding="utf-8")

    for selector in (
        ".repo-item__actions {",
        "grid-template-columns: minmax(0, auto) auto;",
        ".repo-item__actions > .form-status",
        ".check {",
        '.check input[type="checkbox"]',
        ".form-footer {",
        "input:user-invalid",
    ):
        assert selector in css


def test_the_style_sheet_marks_nothing_invalid_before_interaction() -> None:
    css = (WEB_STATIC_DIR / "app.css").read_text(encoding="utf-8")

    # `:invalid` matches a fresh required checkbox; `:user-invalid` waits for
    # the person to touch it or try to submit.
    assert ":invalid" in css
    assert ":user-invalid" in css
    assert "input:invalid" not in css


def test_the_script_refreshes_the_list_without_leaving_the_url() -> None:
    script = (WEB_STATIC_DIR / "delegated.js").read_text(encoding="utf-8")

    assert "data-repo-region" in script
    assert "data-repo-item" in script
    assert "data-repo-empty" in script
    # The answer's own list drops what the server no longer reports...
    assert "data.repositories" in script
    # ...and the same URL is re-read for the markup only the server renders.
    assert "form.action" in script
    assert "DOMParser" in script
    assert 'headers: {"Accept": "text/html"}' in script
    # A row swapped in from the re-read is wired like the original ones.
    assert 'region.querySelectorAll("form[data-delegated-form]"), bind' in script
    # The answer to a removal goes to a line outside the swapped region.
    assert "data-repo-status" in script
    assert "showRegion" in script
    assert "location.reload" not in script
    assert "location.href" not in script


def test_the_window_answer_carries_the_row_and_the_current_list() -> None:
    payload = {
        "state": "completed",
        "result": {
            "operation": "unregister",
            "repository": "alice/one",
            "registered": False,
            "changed": True,
            "registered_repositories": 0,
        },
    }

    answer = window_answer_payload(payload, ["alice/two"])

    assert answer is not payload
    assert "row" not in payload
    assert answer["row"] == {
        "operation": "unregister",
        "repository": "alice/one",
        "registered": False,
        "changed": True,
    }
    assert answer["repositories"] == ["alice/two"]
    # The target's bounded summary is still there, unchanged.
    assert answer["result"]["registered_repositories"] == 0


def test_a_once_answer_is_not_rewritten() -> None:
    # update_pat / add_pat have no managed repository row, and a refusal has no
    # result at all: neither is given a list it never had.
    for payload in (
        {"state": "completed", "result": {"credential": "pat/alice", "rotated": True}},
        {"state": "failed", "error_code": "forbidden"},
    ):
        answer = window_answer_payload(dict(payload), ["alice/one"])

        assert "repositories" not in answer
        assert "row" not in answer


def test_only_a_removal_needs_the_confirmation() -> None:
    assert confirmation_missing({"operation": "unregister"}) is True
    assert confirmation_missing({"operation": "unregister", "confirm": "no"}) is True
    assert confirmation_missing({"operation": "unregister", "confirm": "yes"}) is False
    assert confirmation_missing({"operation": "register"}) is False
    assert confirmation_missing({}) is False


def test_the_once_page_still_renders_its_terminal_decision_form() -> None:
    html = _render()

    # The one-time page keeps approve/deny and has no list to redraw.
    assert 'name="decision" value="approve"' in html
    assert 'name="decision" value="deny"' in html
    assert "data-repo-region" not in html


def test_the_removal_copy_ships_in_all_six_interface_languages() -> None:
    expected = {
        "en": "I confirm I want to remove access to this repository.",
        "zh_CN": "我确认要移除对该仓库的访问权限。",
        "ar": "أؤكّد أنني أريد إزالة صلاحية الوصول إلى هذا المستودع.",
        "fr": "Je confirme vouloir retirer l'accès à ce dépôt.",
        "ru": "Я подтверждаю, что хочу отозвать доступ к этому репозиторию.",
        "es": "Confirmo que quiero retirar el acceso a este repositorio.",
    }
    for locale, text in expected.items():
        assert text in _render_manage(window_mode=True, locale=locale), locale


def test_the_arabic_window_page_is_right_to_left() -> None:
    html = _render_manage(window_mode=True, locale="ar")

    assert 'dir="rtl"' in html
    assert 'dir="ltr"' not in html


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
