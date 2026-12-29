"""Which Congress a date belongs to. Nothing here is configured: a new Congress begins at noon on
January 3 of every odd year (20th Amendment), so the app rolls over by itself."""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/New_York")

# After a new Congress begins, the old one is still fetched for this long: its last votes, bill
# summaries and corrections are published late.
OVERLAP_DAYS = 60


def today() -> date:
    """The date in Washington. Tests replace this to pin the calendar."""
    return datetime.now(UTC).astimezone(EASTERN).date()


def number_on(day: date) -> int:
    """The Congress in office on a date; January 3 itself counts as the new Congress."""
    year = day.year if (day.month, day.day) >= (1, 3) else day.year - 1
    return (year - 1789) // 2 + 1


def start(number: int) -> date:
    return date(1789 + 2 * (number - 1), 1, 3)


def current() -> int:
    return number_on(today())


def sessions(number: int) -> list[str]:
    """Session identifiers, e.g. ['119-1', '119-2']."""
    return [f"{number}-1", f"{number}-2"]


def ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def first_stored(conn: sqlite3.Connection) -> int:
    """The earliest Congress with votes in the database, or the current one if there are none."""
    row = conn.execute("SELECT MIN(CAST(session AS INTEGER)) FROM vote_event WHERE jurisdiction='us'").fetchone()
    return min(row[0], current()) if row[0] else current()
