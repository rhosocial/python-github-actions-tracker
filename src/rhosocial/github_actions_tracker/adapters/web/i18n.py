# src/rhosocial/github_actions_tracker/adapters/web/i18n.py
"""Locale resolution and runtime catalog loading for the browser pages.

Catalogs are ``.po`` files shipped with the package and compiled to an
in-memory ``.mo`` image when first loaded. Locale precedence is the
``RHOSOCIAL_LOCALE`` cookie, then ``Accept-Language``, then English. The cookie
is shared with the user-facing application on the same host.
"""

from __future__ import annotations

import gettext
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from babel.messages.mofile import write_mo
from babel.messages.pofile import read_po

SUPPORTED_LOCALES: tuple[str, ...] = ("en", "zh_CN")
DEFAULT_LOCALE = "en"
LOCALE_COOKIE = "RHOSOCIAL_LOCALE"
LOCALES_DIR = Path(__file__).resolve().parent / "locales"


def normalize_locale(value: str | None) -> str | None:
    if not value:
        return None
    tag = value.strip().replace("-", "_")
    if not tag:
        return None
    lowered = tag.lower()
    if lowered == "en" or lowered.startswith("en_"):
        return "en"
    if lowered == "zh" or lowered.startswith("zh_"):
        return "zh_CN"
    return None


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
