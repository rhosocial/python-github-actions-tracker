# tests/adapters/test_web_format.py
"""Rendering an instant: UTC on the server, the reader's zone in the browser.

The page module is a pure function over a value, so this file needs no
database, no request and no browser.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from rhosocial.github_actions_tracker.adapters.web.format import (
    format_instant,
    instant_iso,
)


def test_a_utc_instant_is_written_with_its_zone_named() -> None:
    at = datetime(2026, 12, 17, 9, 18, 45, tzinfo=timezone.utc)

    assert format_instant(at) == "2026-12-17 09:18 UTC"
    assert instant_iso(at) == "2026-12-17T09:18:45+00:00"


def test_an_offset_instant_is_normalized_before_it_is_shown() -> None:
    shanghai = datetime(2026, 12, 17, 17, 18, tzinfo=timezone(timedelta(hours=8)))

    # Same moment, one representation: the page never shows the writer's offset.
    assert format_instant(shanghai) == "2026-12-17 09:18 UTC"
    assert instant_iso(shanghai) == "2026-12-17T09:18:00+00:00"


def test_a_naive_instant_is_read_as_utc_instead_of_guessing_a_zone() -> None:
    naive = datetime(2026, 12, 17, 9, 18)

    assert format_instant(naive) == "2026-12-17 09:18 UTC"
    assert instant_iso(naive) == "2026-12-17T09:18:00+00:00"


def test_a_zone_and_its_label_are_explicit() -> None:
    at = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)

    # A server-rendered page can name another zone, but only by being told
    # which one: the label is never taken from %Z.
    assert format_instant(at, tz=ZoneInfo("America/New_York"), label="EDT") == (
        "2026-07-01 08:00 EDT"
    )
    # The same zone in January is a different wall time and a different label;
    # daylight saving is why the instant, not the offset, is stored.
    winter = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    assert format_instant(winter, tz=ZoneInfo("America/New_York"), label="EST") == (
        "2026-01-01 07:00 EST"
    )


def test_an_iso_string_is_accepted_so_a_caller_may_pass_one() -> None:
    assert format_instant("2026-12-17T17:18:00+08:00") == "2026-12-17 09:18 UTC"
    assert instant_iso("2026-12-17T17:18:00+08:00") == "2026-12-17T09:18:00+00:00"


def test_an_absent_or_unparseable_value_is_not_invented() -> None:
    assert format_instant(None) == ""
    assert instant_iso(None) == ""
    # A caller that already passed a finished sentence keeps it as it is.
    assert format_instant("2026-12-17 09:18 UTC") == "2026-12-17 09:18 UTC"
    assert instant_iso("2026-12-17 09:18 UTC") == ""
