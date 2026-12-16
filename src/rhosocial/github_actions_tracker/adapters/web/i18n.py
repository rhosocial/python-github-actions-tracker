# src/rhosocial/github_actions_tracker/adapters/web/i18n.py
"""Locale resolution and runtime catalog loading for the browser pages.

Catalogs are ``.po`` files shipped with the package and compiled to an
in-memory ``.mo`` image when first loaded. Locale precedence is the
``RHOSOCIAL_LOCALE`` cookie, then ``Accept-Language``, then English. The cookie
is shared with the user-facing application on the same host.

The shipped set is the six United Nations working languages: English is the
source language, the other five are translated catalogs. Chinese is delivered
only as modern Standard Chinese in simplified script -- a ``zh-TW`` or
``zh-Hant`` reader receives that catalog rather than English, because shipping
a second Chinese catalog would mean maintaining two copies of the same
translation. Close languages are not dropped into English over a dialect
difference: the alias table below maps them to the nearest shipped catalog.
"""

from __future__ import annotations

import gettext
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from babel.messages.mofile import write_mo
from babel.messages.pofile import read_po

SUPPORTED_LOCALES: tuple[str, ...] = ("en", "zh_CN", "ar", "fr", "ru", "es")
DEFAULT_LOCALE = "en"
LOCALE_COOKIE = "RHOSOCIAL_LOCALE"
LOCALES_DIR = Path(__file__).resolve().parent / "locales"

#: Locale for each primary language subtag. Chinese has one shipped catalog:
#: ``zh``, ``zh-CN``, ``zh-TW``, ``zh-HK``, ``zh-Hans*`` and ``zh-Hant*`` all
#: land on it -- the reader gets modern Standard Chinese in simplified script,
#: which is the only Chinese catalog this package carries.
_PRIMARY_LOCALES: dict[str, str] = {
    "en": "en",
    "zh": "zh_CN",
    "ar": "ar",
    "fr": "fr",
    "ru": "ru",
    "es": "es",
}

#: Languages served by the nearest shipped catalog instead of English. Explicit
#: and deliberately short: a language that is not listed here is not guessed at
#: -- German or Japanese stay in English rather than being pushed into a
#: neighboring language the reader may not read.
_NEAREST_LOCALES: dict[str, str] = {
    "pt": "es",  # Portuguese
    "gl": "es",  # Galician
    "ca": "es",  # Catalan
    "uk": "ru",  # Ukrainian
    "be": "ru",  # Belarusian
    "fa": "ar",  # Persian
    "ur": "ar",  # Urdu
}


def normalize_locale(value: str | None) -> str | None:
    """The shipped locale for a language tag, or ``None`` when none is close.

    Only the primary subtag decides; ``es-419``, ``fr-CA`` and ``uk-UA`` are the
    same request as ``es``, ``fr`` and ``uk``. Anything finer-grained would be
    a claim the catalogs cannot keep.
    """
    if not value:
        return None
    tag = value.strip().replace("-", "_")
    primary = tag.split("_", 1)[0].lower()
    if not primary:
        return None
    locale = _PRIMARY_LOCALES.get(primary)
    if locale is None:
        locale = _NEAREST_LOCALES.get(primary)
    return locale


def _quality(part: str) -> float:
    for parameter in part.split(";")[1:]:
        key, _, value = parameter.strip().partition("=")
        if key.lower() != "q":
            continue
        try:
            return float(value)
        except ValueError:
            return 0.0
    return 1.0


def preferred_locale(header: str | None) -> str | None:
    if not header:
        return None
    candidates: list[tuple[float, int, str]] = []
    for index, raw in enumerate(header.split(",")):
        tag = raw.strip().split(";", 1)[0]
        locale = normalize_locale(tag)
        if locale is None:
            continue
        quality = _quality(raw)
        if quality > 0:
            candidates.append((quality, index, locale))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (-item[0], item[1]))
    return candidates[0][2]


def resolve_locale(cookie: str | None, accept_language: str | None) -> str:
    return normalize_locale(cookie) or preferred_locale(accept_language) or DEFAULT_LOCALE


@lru_cache(maxsize=len(SUPPORTED_LOCALES))
def translations(locale: str) -> gettext.NullTranslations:
    if locale == DEFAULT_LOCALE:
        return gettext.NullTranslations()
    path = LOCALES_DIR / locale / "LC_MESSAGES" / "messages.po"
    if not path.is_file():
        return gettext.NullTranslations()
    with path.open("rb") as stream:
        catalog = read_po(stream)
    buffer = BytesIO()
    write_mo(buffer, catalog)
    buffer.seek(0)
    return gettext.GNUTranslations(buffer)


__all__ = [
    "DEFAULT_LOCALE",
    "LOCALES_DIR",
    "LOCALE_COOKIE",
    "SUPPORTED_LOCALES",
    "normalize_locale",
    "preferred_locale",
    "resolve_locale",
    "translations",
]
