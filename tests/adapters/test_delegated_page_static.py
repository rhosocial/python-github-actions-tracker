# tests/adapters/test_delegated_page_static.py
"""Presentation of the delegated confirmation pages, checked without a flow.

Layout and wording are properties of a template plus a stylesheet, so they are
asserted by rendering the template and reading the CSS -- no login, no database,
no browser. The end-to-end walk (issue a link, sign in, redeem it) belongs to
the integration tests.

A repository-management link names one operation and one repository. The page
that opens is about that one action only: the registration page has no removal
form, the removal page has no registration form, and neither carries a field
that could name a different repository.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from rhosocial.github_actions_tracker.adapters.web.format import (
    format_instant,
    instant_iso,
)
from rhosocial.github_actions_tracker.agentplane_app import (
    WEB_STATIC_DIR,
    WEB_TEMPLATES_DIR,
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
            expires_at=datetime(2026, 12, 16, 12, 48, tzinfo=timezone.utc),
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


def test_the_protocol_states_the_expiry_as_utc_iso() -> None:
    from types import SimpleNamespace

    from rhosocial.github_actions_tracker.agentplane_app import _link_projection

    shanghai = datetime(2026, 12, 17, 17, 18, tzinfo=timezone(timedelta(hours=8)))
    link = SimpleNamespace(
        uuid="abc", url="https://web.example/auth/delegated/abc", expires_at=shanghai
    )

    payload = _link_projection(link, None)

    # Machines get one representation: ISO 8601, UTC, explicit offset.
    assert payload["expires_at"] == "2026-12-17T09:18:00+00:00"


def test_the_expiry_is_written_in_utc_not_as_a_raw_iso_string() -> None:
    shanghai = datetime(2026, 12, 16, 12, 48, tzinfo=timezone(timedelta(hours=8)))

    assert format_instant(shanghai) == "2026-12-16 04:48 UTC"
    assert instant_iso(shanghai) == "2026-12-16T04:48:00+00:00"
    assert format_instant(None) == ""


# --- the two repository-management pages --------------------------------------
#
# One link, one operation. The register page and the removal page share the
# header, the answer line and the list; only the one action differs, so only
# that action is actionable.


def _render_manage(
    *,
    operation: str = "register",
    target: str = "alice/two",
    registered: list[str] | None = None,
    window_mode: bool = True,
    note: str | None = None,
    locale: str = "en",
) -> str:
    names = ["alice/one"] if registered is None else registered
    context: dict[str, object] = {
        "purpose": "manage_repos",
        "expires_at": datetime(2026, 12, 16, 12, 48, tzinfo=timezone.utc),
        "reason_labels": [],
        "form_path": "/auth/delegated/abc",
        "csrf_field": "csrf_token",
        "csrf_token": "token",
        "locale": locale,
        "next_path": "/",
        "static_prefix": "",
        "target": target,
        "registered": names,
        "window_mode": window_mode,
        "note": note,
    }
    if operation == "register":
        template = "manage_repos_register.html"
        context["already_registered"] = target in names
    else:
        template = "manage_repos_unregister.html"
        context["target_registered"] = target in names
    return _web_environment(locale).get_template(template).render(**context)


def test_each_management_page_carries_exactly_one_form() -> None:
    register = _render_manage(operation="register")
    removal = _render_manage(operation="unregister", target="alice/one")

    for html in (register, removal):
        # The script names the selector too; the markup carries the form once.
        markup = html.split("<script src=")[0]
        assert markup.count("data-delegated-form") == 1
        assert html.count('name="csrf_token" value="token"') == 1
        assert "<noscript>" in html
        # No destination travels in the form: the link named it.
        assert 'name="operation"' not in html
        assert 'name="repository"' not in html
        # One shared submission script (the framework's), plus this
        # application's list script; neither is copied inline.
        assert 'src="/static/agentplane/delegated.js"' in html
        assert 'src="/static/repo_list.js"' in html
        assert "<script>" not in html
        # The markup never navigates; only the shared script may, on step-up.
        assert "data.redirect" not in markup


def test_the_register_page_offers_no_way_to_remove() -> None:
    html = _render_manage(operation="register")

    assert "This link registers this repository for you." in html
    # The removal affordance does not exist here at all.
    assert 'name="confirm"' not in html
    assert "Remove access" not in html
    assert "data-repo-region" in html


def test_the_removal_page_offers_no_way_to_register() -> None:
    html = _render_manage(operation="unregister", target="alice/one")

    assert "This link removes your access to this repository." in html
    # The registration form does not exist here at all.
    assert "This link registers this repository for you." not in html
    assert 'class="field grow"' not in html
    assert 'name="confirm" value="yes" required' in html


def test_each_page_names_the_one_repository_it_is_about() -> None:
    for operation in ("register", "unregister"):
        html = _render_manage(operation=operation, target="alice/two")

        assert "alice/two" in html
        assert "alice/one" in html  # the list stays as context


def test_an_already_registered_target_has_nothing_to_do() -> None:
    html = _render_manage(operation="register", target="alice/one")

    assert "You already have access to this repository." in html
    # The form block stays in the document so the script can bring it back if a
    # later use removes the registration, but it is not shown.
    assert "data-action-form hidden" in html
    assert not re.search(r"data-action-empty hidden", html)


def test_an_unregistered_target_has_nothing_to_remove() -> None:
    html = _render_manage(operation="unregister", target="alice/none")

    assert "You do not have access to this repository." in html
    assert "data-action-form hidden" in html
    assert not re.search(r"data-action-empty hidden", html)


def test_the_removal_requires_the_confirmation_box() -> None:
    html = _render_manage(operation="unregister", target="alice/one")

    assert '<label class="check">' in html
    # The sentence says what ticking it does; "unregister" is a field value,
    # not something to show a person.
    assert "I confirm I want to remove access to this repository." in html
    assert 'name="confirm" value="yes" required' in html
    assert 'class="button button--danger button--small"' in html


def test_the_answer_line_sits_outside_the_redrawn_region() -> None:
    for operation in ("register", "unregister"):
        html = _render_manage(operation=operation, target="alice/one")

        # The region is redrawn after an operation; the answer must not be in
        # it, or it would vanish with the row it answered.
        assert html.count("data-repo-status") == 1
        assert html.index("data-repo-status") < html.index("data-repo-region")
        start = html.rindex("<p", 0, html.index("data-repo-status"))
        end = html.index(">", html.index("data-repo-status"))
        line = html[start:end]
        assert 'role="status"' in line
        assert 'aria-live="polite"' in line
        assert "hidden" in line


def test_the_window_page_renders_a_list_the_script_can_rewrite() -> None:
    html = _render_manage(operation="register", target="alice/two")

    # One region, one list, one row per registered repository: the answer is
    # applied to these nodes, not to a second copy of the list.
    assert html.count("data-repo-region") == 1
    assert html.count("data-repo-list") == 1
    # One rendered row, plus the one-row template the script clones per name.
    assert html.count("data-repo-item-template") == 1
    assert html.count("data-repo-item data-repo-name") == 1
    assert 'data-repo-name="alice/one"' in html
    assert "data-repo-item-template" in html
    assert 'data-window-mode="register"' in html
    assert html.count('data-window="yes"') == 1


def test_an_empty_list_offers_its_own_sentence_instead_of_a_bare_ul() -> None:
    html = _render_manage(operation="register", target="alice/two", registered=[])

    assert "data-repo-name" not in html
    # The empty message lives in the same region, so a redraw swaps both.
    region = html[html.index("data-repo-region") :]
    assert 'class="empty" data-repo-empty>' in region
    assert "You have not registered any repository yet." in region


def test_a_non_empty_list_hides_the_empty_sentence() -> None:
    html = _render_manage(operation="register")

    assert "data-repo-empty hidden>" in html


def test_every_expiry_is_a_time_element_with_a_utc_instant() -> None:
    html = _render_manage(operation="register")

    # The server states the zone it knows; the browser may refine it.
    assert '<time datetime="2026-12-16T12:48:00+00:00">2026-12-16 12:48 UTC</time>' in html
    # The client half is the shared script's own time block, on every
    # delegated page -- one implementation, not one per page.
    assert 'src="/static/agentplane/delegated.js"' in html
    assert "time_local.js" not in html


def test_the_note_is_written_above_the_region_and_hidden_when_absent() -> None:
    with_note = _render_manage(operation="register", note="3 uses left")

    assert "data-delegated-remaining>3 uses left" in with_note
    assert with_note.index("data-delegated-remaining") < with_note.index("data-repo-region")

    without = _render_manage(operation="register", note=None)
    assert "data-delegated-remaining hidden" in without


def test_the_window_layout_styles_exist() -> None:
    css = (WEB_STATIC_DIR / "app.css").read_text(encoding="utf-8")

    for selector in (
        ".repo-item__actions {",
        "grid-template-columns: minmax(0, auto) auto;",
        ".check {",
        '.check input[type="checkbox"]',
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


def test_the_script_draws_the_list_from_the_answer_instead_of_a_reread() -> None:
    script = (WEB_STATIC_DIR / "repo_list.js").read_text(encoding="utf-8")

    assert "data-repo-region" in script
    assert "data-repo-item" in script
    assert "data-repo-empty" in script
    assert "data-repo-item-template" in script
    assert "data-action-form" in script
    assert "data-action-empty" in script
    assert "data-window-mode" in script
    # The answer carries both the row and the list the caller now has...
    assert "detail.answer.repositories" in script
    assert "detail.answer.row" in script
    # ...so rows are cloned from the template and filled with text, and
    # nothing re-reads the page or composes markup.
    assert "textContent" in script
    assert "innerHTML" not in script
    assert "insertAdjacentHTML" not in script
    assert "DOMParser" not in script
    assert "fetch(" not in script
    # The answer goes to a line outside the redrawn region, in the shared
    # script's own words -- this file never composes a sentence.
    assert "data-repo-status" in script
    assert "detail.message" in script
    assert "delegated:settled" in script
    # Nothing here submits: the shared script owns that.
    assert 'method: "POST"' not in script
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
    assert confirmation_missing({}, operation="unregister") is True
    assert confirmation_missing({"confirm": "no"}, operation="unregister") is True
    assert confirmation_missing({"confirm": "yes"}, operation="unregister") is False
    assert confirmation_missing({}, operation="register") is False
    # The operation is the link's, so a form cannot claim to be a registration.
    assert confirmation_missing({}, operation="") is False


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
        html = _render_manage(operation="unregister", target="alice/one", locale=locale)
        assert text in html, locale


def test_the_two_pages_say_their_own_sentence_in_all_six_languages() -> None:
    expected = {
        "en": (
            "This link registers this repository for you.",
            "This link removes your access to this repository.",
        ),
        "zh_CN": (
            "此链接将为你登记该仓库。",
            "此链接将移除你对该仓库的访问权限。",
        ),
        "ar": (
            "يسجّل هذا الرابط هذا المستودع لك.",
            "يزيل هذا الرابط وصولك إلى هذا المستودع.",
        ),
        "fr": (
            "Ce lien enregistre ce dépôt pour vous.",
            "Ce lien retire votre accès à ce dépôt.",
        ),
        "ru": (
            "Эта ссылка зарегистрирует этот репозиторий за вас.",
            "Эта ссылка отзовёт ваш доступ к этому репозиторию.",
        ),
        "es": (
            "Este enlace registra este repositorio para usted.",
            "Este enlace quita su acceso a este repositorio.",
        ),
    }
    for locale, (register_text, removal_text) in expected.items():
        register = _render_manage(operation="register", locale=locale)
        removal = _render_manage(operation="unregister", target="alice/one", locale=locale)
        assert register_text in register, locale
        assert removal_text in removal, locale


def test_the_arabic_window_page_is_right_to_left() -> None:
    html = _render_manage(operation="register", locale="ar")

    assert 'dir="rtl"' in html
    assert 'dir="ltr"' not in html


def test_the_page_loads_the_framework_script_and_carries_no_inline_copy() -> None:
    html = _render_manage(operation="register")

    assert html.count('src="/static/agentplane/delegated.js"') == 1
    assert html.count('src="/static/repo_list.js"') == 1
    # Nothing is inlined: the policy forbids it and the copy would drift.
    assert "<script>" not in html
    # The one navigation a page may perform (step-up) lives in the shared
    # script, not here.
    assert "location.assign" not in html
    assert "location.reload" not in html
    assert "location.href" not in html


def test_no_template_carries_an_inline_script_or_an_event_attribute() -> None:
    for path in sorted(WEB_TEMPLATES_DIR.glob("*.html")):
        text = path.read_text(encoding="utf-8")
        for tag in re.findall(r"<script\b[^>]*>", text):
            assert "src=" in tag, path.name
        assert not re.search(r"\son[a-z]+\s*=", text, re.IGNORECASE), path.name


def test_the_management_pages_carry_the_hooks_the_script_needs() -> None:
    for operation in ("register", "unregister"):
        html = _render_manage(operation=operation, target="alice/two")

        assert "data-repo-item-template" in html
        assert f'data-window-mode="{operation}"' in html
        assert "data-action-form" in html
        assert "data-action-empty" in html


def test_every_rendered_page_loads_the_framework_script() -> None:
    pages = [_render(), _render_manage(operation="register")]
    pages.append(_render_manage(operation="unregister", target="alice/one"))

    for html in pages:
        assert 'src="/static/agentplane/delegated.js"' in html


def test_the_reusable_window_page_uses_the_shared_contract() -> None:
    html = (
        _web_environment("en")
        .get_template("delegated_window.html")
        .render(
            purpose="manage_repos",
            expires_at=datetime(2026, 12, 16, 12, 48, tzinfo=timezone.utc),
            fields={"repository": "alice/one"},
            form_path="/auth/delegated/abc",
            csrf_field="csrf_token",
            csrf_token="token",
            locale="en",
            next_path="/",
            max_uses=5,
            uses=1,
        )
    )

    # The window keeps its in-place answer, now through the framework's own
    # hooks: the form is the shared one, reusable, and the copy is the shipped
    # catalogue rather than strings this file invents.
    assert html.count("data-delegated-form") == 1
    assert 'data-window="yes"' in html
    assert "data-delegated-status" in html
    assert "data-delegated-result" in html
    assert "data-delegated-remaining" in html
    assert "data-delegated-messages" in html
    assert 'src="/static/agentplane/delegated.js"' in html
    assert "<script>" not in html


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
            expires_at=datetime(2026, 12, 16, 12, 48, tzinfo=timezone.utc),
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
