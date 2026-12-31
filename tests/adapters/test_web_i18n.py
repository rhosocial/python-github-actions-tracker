# tests/adapters/test_web_i18n.py
"""The six shipped languages: resolution, catalogues, and the right-to-left page.

Everything here is static. Locale resolution is a pure function over the cookie
and the ``Accept-Language`` header, a catalogue is a file, and a page is the real
template rendered once against the real catalogue. The walk through a request --
cookie set, redirect, page in the new language -- belongs to the integration
tests.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from babel.messages.pofile import read_po

from rhosocial.github_actions_tracker.adapters.web.i18n import (
    DEFAULT_LOCALE,
    LOCALES_DIR,
    SUPPORTED_LOCALES,
    normalize_locale,
    preferred_locale,
    resolve_locale,
    translations,
)
from rhosocial.github_actions_tracker.adapters.web.self_service import _environment
from rhosocial.github_actions_tracker.adapters.web.shell import STATIC_DIR

#: Every locale that ships a catalogue; ``en`` is the source language.
TRANSLATED_LOCALES: tuple[str, ...] = tuple(
    code for code in SUPPORTED_LOCALES if code != DEFAULT_LOCALE
)

#: Each language as its own readers write it. A language name is never
#: translated: it is the one label a reader in the wrong language recognizes.
NATIVE_NAMES: dict[str, str] = {
    "en": "English",
    "zh_CN": "简体中文",
    "ar": "العربية",
    "fr": "Français",
    "ru": "Русский",
    "es": "Español",
}

#: The page heading and the approve button, as one representative pair per
#: language: the heading proves the format string survived, the button proves
#: the form's own vocabulary did.

_PLACEHOLDER = re.compile(r"%\((\w+)\)s")


def _catalog_path(code: str) -> Path:
    return LOCALES_DIR / code / "LC_MESSAGES" / "messages.po"


def _messages(path: Path) -> dict[str, str]:
    with path.open("rb") as stream:
        catalog = read_po(stream)
    return {message.id: message.string for message in catalog if message.id}


def _required_msgids() -> set[str]:
    """Every string a page can ask for, across both sources.

    ``zh_CN`` is the maintained catalogue, so it carries the strings the
    templates ask for indirectly (``gettext(message)``, the error vocabulary,
    field and state names); ``messages.pot`` is what the extractor sees. Neither
    file is complete on its own, and a catalogue must cover both.
    """
    required = set(_messages(_catalog_path("zh_CN")))
    required |= set(_messages(LOCALES_DIR / "messages.pot"))
    return required


REQUIRED_MSGIDS = _required_msgids()


def _render(locale: str | None, *, prefix: str = "") -> str:
    task = SimpleNamespace(
        uuid="abc",
        action_id="pat_update",
        target_key="alice-pat",
        intent="rotate the stored token",
        state="pending",
        source=None,
        outcome=None,
        expires_at="2026-12-16 12:48 UTC",
        target={"credential_name": "alice-pat"},
    )
    context: dict[str, object] = {
        "task": task,
        "terminal": False,
        "needs_secret": True,
        "csrf_field": "csrf_token",
        "csrf_token": "token",
        "next_path": "/",
        "static_prefix": "",
        "locale_prefix": prefix,
    }
    if locale is not None:
        context["locale"] = locale
    return _environment(locale or DEFAULT_LOCALE).get_template("task.html").render(**context)


# -- resolution -------------------------------------------------------------


def test_the_shipped_set_is_the_six_un_working_languages() -> None:
    assert SUPPORTED_LOCALES == ("en", "zh_CN", "ar", "fr", "ru", "es")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("en", "en"),
        ("en-GB", "en"),
        ("EN_us", "en"),
        ("ar", "ar"),
        ("ar-SA", "ar"),
        ("ar-EG", "ar"),
        ("fr", "fr"),
        ("fr-FR", "fr"),
        ("fr-CA", "fr"),
        ("ru", "ru"),
        ("ru-RU", "ru"),
        ("es", "es"),
        ("es-ES", "es"),
        ("es-419", "es"),
        ("es-MX", "es"),
    ],
)
def test_a_shipped_language_keeps_its_primary_subtag(value: str, expected: str) -> None:
    assert normalize_locale(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "zh",
        "zh-CN",
        "zh_CN",
        "zh-TW",
        "zh-HK",
        "zh-MO",
        "zh-Hans",
        "zh-Hans-CN",
        "zh-Hant",
        "zh-Hant-TW",
    ],
)
def test_every_chinese_variant_is_served_the_one_chinese_catalogue(value: str) -> None:
    # One Chinese catalogue ships, in simplified script: a reader who asks for
    # traditional Chinese is served modern Standard Chinese rather than dropped
    # into English over a script difference.
    assert normalize_locale(value) == "zh_CN"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("pt", "es"),
        ("pt-BR", "es"),
        ("pt-PT", "es"),
        ("gl", "es"),
        ("gl-ES", "es"),
        ("ca", "es"),
        ("ca-ES", "es"),
        ("uk", "ru"),
        ("uk-UA", "ru"),
        ("be", "ru"),
        ("be-BY", "ru"),
        ("fa", "ar"),
        ("fa-IR", "ar"),
        ("ur", "ar"),
        ("ur-PK", "ar"),
    ],
)
def test_a_close_language_gets_the_nearest_catalogue(value: str, expected: str) -> None:
    assert normalize_locale(value) == expected


@pytest.mark.parametrize("value", ["de", "de-DE", "ja", "ja-JP", "ko-KR", "sv-SE", "xx"])
def test_an_unrelated_language_is_not_guessed_at(value: str) -> None:
    # The alias table is explicit; anything outside it stays in English instead
    # of being pushed into a neighboring language the reader may not read.
    assert normalize_locale(value) is None
    assert resolve_locale(None, value) == DEFAULT_LOCALE


@pytest.mark.parametrize("value", [None, "", "   ", "-", "_"])
def test_an_empty_tag_resolves_to_no_language(value: str | None) -> None:
    assert normalize_locale(value) is None


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("fr-FR,fr;q=0.9,en;q=0.8", "fr"),
        ("en;q=0.5,ar", "ar"),
        ("de-DE,en;q=0.3", "en"),
        ("pt-BR,pt;q=0.9,en;q=0.5", "es"),
        ("de,ja;q=0.9", None),
        ("es;q=0", None),
        ("fr;q=0,es;q=0.1", "es"),
        ("", None),
        (None, None),
    ],
)
def test_accept_language_orders_by_quality_then_position(
    header: str | None, expected: str | None
) -> None:
    assert preferred_locale(header) == expected


def test_the_cookie_decides_before_the_header() -> None:
    assert resolve_locale("ru", "fr-FR,fr;q=0.9") == "ru"
    # The cookie carries a variant, not a shipped code.
    assert resolve_locale("zh-TW", "fr") == "zh_CN"
    assert resolve_locale("pt-BR", "en") == "es"


def test_a_cookie_naming_an_unsupported_language_falls_through_to_the_header() -> None:
    assert resolve_locale("de-DE", "uk-UA") == "ru"
    assert resolve_locale("xx", None) == DEFAULT_LOCALE


def test_without_any_preference_the_source_language_is_used() -> None:
    assert resolve_locale(None, None) == "en"


# -- catalogues -------------------------------------------------------------


@pytest.mark.parametrize("code", TRANSLATED_LOCALES)
def test_each_catalogue_ships_in_the_package_and_names_its_language(code: str) -> None:
    assert _catalog_path(code).is_file()

    info = translations(code).info()

    assert info["language"] == code
    assert info["content-type"] == "text/plain; charset=utf-8"
    assert info["plural-forms"]


@pytest.mark.parametrize("code", TRANSLATED_LOCALES)
def test_every_string_the_interface_can_show_is_translated(code: str) -> None:
    messages = _messages(_catalog_path(code))

    assert sorted(REQUIRED_MSGIDS - messages.keys()) == []
    assert sorted(msgid for msgid, text in messages.items() if not text) == []


@pytest.mark.parametrize("code", TRANSLATED_LOCALES)
def test_placeholders_survive_translation_in_order(code: str) -> None:
    for msgid, text in _messages(_catalog_path(code)).items():
        assert _PLACEHOLDER.findall(text) == _PLACEHOLDER.findall(msgid), msgid


def test_the_arabic_page_declares_right_to_left() -> None:
    html = _render("ar")

    assert '<html lang="ar" dir="rtl">' in html


@pytest.mark.parametrize("code", ["en", "zh_CN", "fr", "ru", "es"])
def test_every_other_page_declares_left_to_right(code: str) -> None:
    html = _render(code)

    assert 'dir="ltr"' in html
    assert 'dir="rtl"' not in html


def test_the_switcher_is_a_dropdown_in_the_top_bar() -> None:
    html = _render("en")

    topbar = html.split("</header>", 1)[0]
    assert 'class="locale-switch__select"' in topbar
    assert "<select" in topbar
    # The navigation is a script with the policy's blessing, not an inline
    # handler: the top bar only names the hook.
    assert "data-locale-switch" in topbar
    assert "onchange=" not in topbar
    assert 'class="footer__lang"' not in html


def test_the_switcher_offers_all_six_languages_in_their_own_language() -> None:
    html = _render("en")

    for code, name in NATIVE_NAMES.items():
        assert name in html
        assert f'value="/locale/{code}?next=/"' in html


def test_the_switcher_keeps_the_prefix_of_the_surface_it_is_on() -> None:
    html = _render("ar", prefix="/admin")

    for code in SUPPORTED_LOCALES:
        assert f'value="/admin/locale/{code}?next=/"' in html


def test_the_switcher_marks_exactly_one_current_language() -> None:
    html = _render("ru")

    options = re.findall(r"<option\b[^>]*>.*?</option>", html, re.S)
    selected = [option for option in options if " selected" in option]

    assert len(selected) == 1
    assert "Русский" in selected[0]


def test_the_switcher_falls_back_to_english_when_no_locale_is_given() -> None:
    html = _render(None)

    options = re.findall(r"<option\b[^>]*>.*?</option>", html, re.S)
    selected = [option for option in options if " selected" in option]

    assert len(selected) == 1
    assert "English" in selected[0]


def test_the_stylesheet_mirrors_itself_instead_of_hard_coding_left() -> None:
    css = (STATIC_DIR / "app.css").read_text(encoding="utf-8")

    assert '[dir="rtl"]' in css
    assert "text-align: left" not in css
    assert "inset-inline-start" in css
    assert "inset-inline-end" in css


#: A template's literal ``gettext("...")`` call.
GETTEXT_LITERAL = re.compile(r"gettext\([\"']([^\"']+)[\"']\)")

#: The templates this adapter ships.
TEMPLATES_DIR = LOCALES_DIR.parent / "templates"


def test_every_literal_a_template_asks_for_is_in_the_catalogues() -> None:
    """A page string must reach the template catalogue and every language.

    The task and manage pages were once written without running the extractor,
    so their body stayed English under a translated shell. This fails on that
    shape: the string is asked for by a template, it is not in the pot, and it
    is therefore in no catalogue.
    """
    used: set[str] = set()
    for path in TEMPLATES_DIR.rglob("*.html"):
        used.update(GETTEXT_LITERAL.findall(path.read_text(encoding="utf-8")))
    assert used

    template = _messages(LOCALES_DIR / "messages.pot")
    absent = sorted(message for message in used if message not in template)
    assert absent == [], f"run pybabel extract; missing from the pot: {absent}"

    for code in TRANSLATED_LOCALES:
        catalogue = _messages(_catalog_path(code))
        missing = sorted(message for message in used if not catalogue.get(message))
        assert missing == [], (code, missing)
