# src/rhosocial/github_actions_tracker/adapters/web/format.py
"""Rendering an instant for a page, never for data.

Storage keeps an aware UTC datetime and every protocol field carries ISO 8601
with an offset; only the last step -- the page -- turns one into something a
person reads, and it says which zone it is. The browser may refine the zone
from ``<time datetime>``; this module supplies the fallback so the page is
self-consistent without JavaScript and in a static render.

The zone label is always written explicitly. ``%Z`` is not used: its output
differs between platforms and may be empty.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

#: The only zone a server-side render claims without knowing the reader.
DEFAULT_ZONE_LABEL = "UTC"

#: One format for every page: unambiguous, sortable, and never localized.
_INSTANT_FORMAT = "%Y-%m-%d %H:%M"


def _moment(value: Any) -> datetime | None:
    """The instant a value denotes, or ``None`` when it denotes none.

    A datetime is taken as it is; an ISO string is parsed (so a caller that
    already formatted one keeps working); a naive datetime is read as UTC,
    because storage is always aware and guessing the local zone is worse.
    """
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str) and value:
        try:
            moment = datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        return None
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment


def format_instant(value: Any, *, tz: Any = timezone.utc, label: str = DEFAULT_ZONE_LABEL) -> str:
    """The sentence a page shows for an instant: wall time plus its zone."""
    if value is None:
        return ""
    moment = _moment(value)
    if moment is None:
        # Not an instant (a caller passed a finished sentence): show it as is
        # rather than inventing a time.
        return str(value)
    return f"{moment.astimezone(tz).strftime(_INSTANT_FORMAT)} {label}"


def instant_iso(value: Any) -> str:
    """The same instant as a machine-readable attribute, always UTC."""
    moment = _moment(value)
    if moment is None:
        return ""
    return moment.astimezone(timezone.utc).isoformat()


def install_filters(environment: Any) -> None:
    """Register the two filters every page environment shares."""
    environment.filters["instant"] = format_instant
    environment.filters["instant_iso"] = instant_iso
