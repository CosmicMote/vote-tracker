"""Keep the tracked members current when a seat changes hands.

What is tracked is a delegation, so when a tracked member leaves office, tracking passes to
whoever holds the same seat next: the same House district, or the same Senate class. The
departed member moves to members.former, which keeps them in the digests of the weeks they served.

A seat can stay vacant for months (a death or resignation before a special election), so each open
seat is remembered in sync_state until the member list names someone for it.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass

from . import congress, db
from .config import Settings, load_settings
from .config_store import config_lock, save_settings
from .sources.legislators import Crosswalk, Person, Term

log = logging.getLogger(__name__)

OPEN_SEAT = "open_seat:"  # + seat key; cursor: Bioguide ID of the tracked member who left it


def seat_key(t: Term) -> str:
    """'house:CO:5' or 'senate:CO:3' (class)."""
    return f"{t.chamber}:{t.state}:{t.district if t.chamber == 'house' else t.senate_class}"


def seat_label(key: str) -> str:
    chamber, state, which = key.split(":")
    return f"{state}-{which}" if chamber == "house" else f"{state} Senate (class {which})"


def holder(crosswalk: Crosswalk, key: str) -> Person | None:
    """The member who holds a seat now."""
    found = [p for p in crosswalk.current.values() if p.terms and seat_key(p.terms[-1]) == key]
    return max(found, key=lambda p: p.terms[-1].start, default=None)


def stored_terms(conn: sqlite3.Connection, bioguide: str) -> list[Term]:
    rows = conn.execute(
        "SELECT t.* FROM legislator_term t JOIN legislator l ON l.id = t.legislator_id"
        " WHERE l.bioguide_id=? ORDER BY t.start_date",
        (bioguide,),
    ).fetchall()
    return [Term(r["chamber"], r["state"], r["district"], r["senate_class"], r["start_date"], r["end_date"]) for r in rows]


def open_seats(conn: sqlite3.Connection) -> dict[str, str]:
    rows = conn.execute(
        "SELECT source, cursor FROM sync_state WHERE source LIKE ? ORDER BY source", (OPEN_SEAT + "%",)
    ).fetchall()
    return {r["source"].removeprefix(OPEN_SEAT): r["cursor"] for r in rows}


@dataclass
class Plan:
    tracked: list[str]
    former: list[str]
    open: dict[str, str]  # seats still waiting for someone
    changes: list[str]  # for the log and the job's stats


def _vacated(conn: sqlite3.Connection, crosswalk: Crosswalk, bioguide: str) -> Term | None:
    """The seat a tracked member has given up since the last run, if any."""
    before = stored_terms(conn, bioguide)
    person = crosswalk.current.get(bioguide)
    if person:  # still in Congress; only a move from the House to the Senate opens a seat
        moved = before and before[-1].chamber == "house" and person.chamber == "senate"
        return before[-1] if moved else None
    gone = crosswalk.by_bioguide.get(bioguide)  # listed among the former members
    if gone and gone.terms:
        return gone.terms[-1]
    # Missing from both lists: believe it only once their last known term is over.
    if before and before[-1].end <= congress.today().isoformat():
        return before[-1]
    return None


def plan(conn: sqlite3.Connection, crosswalk: Crosswalk, tracked: list[str], former: list[str]) -> Plan:
    seats = {k: b for k, b in open_seats(conn).items() if b in tracked or b in former}
    out: list[str] = []
    gone = list(former)
    changes: list[str] = []

    def fill(key: str, left: str) -> None:
        person = holder(crosswalk, key)
        if person is None or person.bioguide == left:
            if key not in seats:
                changes.append(f"{seat_label(key)}: {left} left; the seat is vacant")
            seats[key] = left
            return
        seats.pop(key, None)
        if person.bioguide not in tracked and person.bioguide not in out:
            out.append(person.bioguide)
        changes.append(f"{seat_label(key)}: {person.name} ({person.bioguide}) follows {left}")

    waiting = list(seats.items())
    for b in tracked:
        term = _vacated(conn, crosswalk, b)
        if b in crosswalk.current or term is None:
            out.append(b)
        elif b not in gone:
            gone.append(b)
        if term is not None:
            fill(seat_key(term), b)
    for key, left in waiting:
        if key in seats:
            fill(key, left)
    return Plan(out, [b for b in gone if b not in out], seats, changes)


def follow_seats(conn: sqlite3.Connection, settings: Settings, crosswalk: Crosswalk) -> list[str]:
    """Apply seat changes to config.toml and to `settings` in place. Returns what changed."""
    with config_lock:
        # Plan against the file, not `settings`: the user may have saved since this job started.
        latest = load_settings(settings.path) if settings.path and settings.path.exists() else settings
        members = latest.members
        p = plan(conn, crosswalk, members.tracked, members.former)
        if (p.tracked, p.former) != (members.tracked, members.former):
            members.tracked, members.former = p.tracked, p.former
            if latest.path:
                save_settings(latest.path, latest)
        settings.members.tracked, settings.members.former = list(members.tracked), list(members.former)
        if p.open != open_seats(conn):
            conn.execute("DELETE FROM sync_state WHERE source LIKE ?", (OPEN_SEAT + "%",))
            for key, left in p.open.items():
                db.set_sync(conn, OPEN_SEAT + key, left)
        conn.commit()
    for change in p.changes:
        log.info("tracked seat changed: %s", change)
    return p.changes
