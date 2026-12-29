"""A new Congress: the number follows the calendar, both Congresses are fetched around the changeover,
a tracked seat passes to whoever holds it next, and past weeks keep showing who served then."""

import json
from contextlib import closing
from datetime import UTC, date, datetime

import pytest

from conftest import TRACKED, fixture_text
from tracker import analyze, congress, db, pipeline
from tracker.config import load_settings
from tracker.ingest import (
    IngestResult, Sources, ensure_crosswalk, expecting_change, run_ingest, select_targets, session_begins)
from tracker.normalize import run_normalize
from tracker.normalize.common import bill_web_url
from tracker.render import DigestBuilder
from tracker.sources.congress_gov import Fetched
from tracker.sources.http import HttpError
from tracker.succession import open_seats

TZ = "America/Denver"
NEW_REP = "K000999"
NEW_SEN = "S009999"


def entry(bioguide, last, *terms):
    return {"id": {"bioguide": bioguide}, "name": {"first": "New", "last": last, "official_full": f"New {last}"},
            "terms": [{"party": "Democrat", "state": "CO", **t} for t in terms]}


def rep(start, end, district=1):
    return {"type": "rep", "district": district, "start": start, "end": end}


def sen(start, end, cls):
    return {"type": "sen", "class": cls, "start": start, "end": end}


def people(name):
    return json.loads(fixture_text("legislators", f"legislators-{name}.json"))


class Lists:
    """The two congress-legislators files, as published at some point."""

    def __init__(self):
        self.current, self.former = people("current"), people("historical")

    def leave(self, bioguide, end=None):
        gone = next(p for p in self.current if p["id"]["bioguide"] == bioguide)
        self.current.remove(gone)
        if end:
            gone["terms"][-1]["end"] = end
        self.former.append(gone)

    def join(self, *entries):
        self.current += entries


@pytest.fixture
def lists(monkeypatch):
    out = Lists()
    monkeypatch.setattr("tracker.ingest.fetch_crosswalk", lambda http, url: Fetched(
        url=url, text=json.dumps(out.former if "historical" in url else out.current)))
    return out


@pytest.fixture
def cfg(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(f"""\
[members]
tracked = ["D000197", "B001267", "H000273"]  # my delegation

[congress]
number = 119

[storage]
db_path = "{tmp_path}/t.db"
log_dir = "{tmp_path}/logs"
output_dir = "{tmp_path}/digests"
""")
    return path


@pytest.fixture
def ready(conn, cfg, lists):
    """Settings and a database as they stand at the end of the 119th Congress."""
    s = load_settings(cfg)
    refresh(conn, s)
    run_normalize(conn, s)
    return s


def refresh(conn, s):
    result = IngestResult()
    ensure_crosswalk(conn, s, None, result, datetime(2027, 1, 5, tzinfo=UTC), force=True)
    return result


def on(monkeypatch, *ymd):
    monkeypatch.setattr(congress, "today", lambda: date(*ymd))


def shown(conn, *ymd):
    members = analyze.tracked_members(conn, analyze.week_containing(date(*ymd), TZ))
    return [(m["bioguide_id"], m["chamber"]) for m in members]


def test_congress_follows_the_calendar():
    assert [congress.number_on(date(*d)) for d in ((2025, 1, 2), (2025, 1, 3), (2027, 1, 2), (2027, 1, 3), (2028, 12, 31))] == [
        118, 119, 119, 120, 120]
    assert congress.start(120) == date(2027, 1, 3)
    assert bill_web_url("121", "hr", "1") == "https://www.congress.gov/bill/121st-congress/house-bill/1"


def test_pinned_congress_number_in_an_old_config_is_ignored(cfg):
    from tracker.config_store import save_settings

    s = load_settings(cfg)
    s.digest.top_n = 3
    save_settings(cfg, s)
    assert "[congress]" not in cfg.read_text() and "# my delegation" in cfg.read_text()


def test_defeated_representative_is_succeeded_in_the_same_district(conn, cfg, ready, lists, monkeypatch):
    on(monkeypatch, 2027, 1, 5)
    lists.leave("D000197")
    lists.join(entry("X000001", "Elsewhere", rep("2027-01-03", "2029-01-03", 5)),
               entry(NEW_REP, "Rep", rep("2027-01-03", "2029-01-03")))
    result = refresh(conn, ready)
    assert result.seat_changes == [f"CO-1: New Rep ({NEW_REP}) follows D000197"]
    saved = load_settings(cfg).members
    assert saved == ready.members  # the running job sees it too
    assert (saved.tracked, saved.former) == ([NEW_REP, "B001267", "H000273"], ["D000197"])
    assert "# my delegation" in cfg.read_text()
    run_normalize(conn, ready)
    assert shown(conn, 2025, 11, 12)[0] == ("D000197", "house")
    assert shown(conn, 2027, 1, 6)[0] == (NEW_REP, "house")
    assert {b for b, _ in shown(conn, 2026, 12, 30)} == {*TRACKED, NEW_REP}  # the week of the changeover
    assert refresh(conn, ready).seat_changes == []  # settled


def test_senator_is_succeeded_in_the_same_class(conn, ready, lists, monkeypatch):
    on(monkeypatch, 2027, 1, 20)
    lists.leave("B001267", "2027-01-12")
    lists.join(entry(NEW_SEN, "Senator", sen("2027-01-13", "2028-11-07", 3)))  # no LIS ID yet, as when first listed
    refresh(conn, ready)
    assert ready.members.tracked == ["D000197", NEW_SEN, "H000273"]


def test_vacant_seat_waits_for_the_special_election(conn, ready, lists, monkeypatch):
    lists.leave("D000197", "2026-12-01")
    assert refresh(conn, ready).seat_changes == ["CO-1: D000197 left; the seat is vacant"]
    assert ready.members.tracked == ["B001267", "H000273"] and open_seats(conn) == {"house:CO:1": "D000197"}
    assert expecting_change(conn, ready)  # so the list is checked daily
    run_normalize(conn, ready)
    assert refresh(conn, ready).seat_changes == []  # reported once
    lists.join(entry(NEW_REP, "Rep", rep("2027-04-01", "2029-01-03")))
    refresh(conn, ready)
    assert ready.members.tracked == ["B001267", "H000273", NEW_REP] and open_seats(conn) == {}


def test_representative_who_becomes_senator(conn, ready, lists, monkeypatch):
    on(monkeypatch, 2027, 1, 5)
    lists.leave("H000273")
    next(p for p in lists.current if p["id"]["bioguide"] == "D000197")["terms"].append(
        {"state": "CO", "party": "Democrat", **sen("2027-01-03", "2033-01-03", 2)})
    lists.join(entry(NEW_REP, "Rep", rep("2027-01-03", "2029-01-03")))
    refresh(conn, ready)
    assert sorted(ready.members.tracked) == sorted(["D000197", NEW_REP, "B001267"])
    assert ready.members.former == ["H000273"]
    run_normalize(conn, ready)
    assert ("D000197", "house") in shown(conn, 2025, 11, 12) and ("D000197", "senate") in shown(conn, 2027, 1, 13)


def test_member_missing_from_both_lists_mid_term_stops_nothing(conn, cfg, ready, lists):
    lists.current = [p for p in lists.current if p["id"]["bioguide"] != "D000197"]
    refresh(conn, ready)
    assert load_settings(cfg).members.tracked == TRACKED
    run_normalize(conn, ready)  # does not raise


def test_seat_change_keeps_what_the_user_saved_meanwhile(conn, cfg, ready, lists):
    cfg.write_text(cfg.read_text().replace(', "H000273"]', "]") + "\n[digest]\ntop_n = 4\n")
    lists.leave("D000197", "2026-12-01")
    lists.join(entry(NEW_REP, "Rep", rep("2026-12-15", "2029-01-03")))
    refresh(conn, ready)
    saved = load_settings(cfg)
    assert saved.members.tracked == [NEW_REP, "B001267"] and saved.digest.top_n == 4


def test_reelection_alone_refreshes_analyzed_weeks(conn, ready, lists):
    before = pipeline.analysis_signature(conn, ready)
    next(p for p in lists.current if p["id"]["bioguide"] == "D000197")["terms"].append(
        {"state": "CO", "party": "Democrat", **rep("2027-01-03", "2029-01-03")})
    refresh(conn, ready)
    run_normalize(conn, ready)
    assert pipeline.analysis_signature(conn, ready) != before


def test_new_session_is_fetched_from_its_start_however_late(conn):
    db.set_sync(conn, "house_votes:119-1", "0")
    assert session_begins(conn, "house_votes", [119, 120]) == {}  # first install: just the corrections window
    db.set_sync(conn, "house_votes:119-2", "340")
    assert session_begins(conn, "house_votes", [119, 120]) == {"120-1": "2027-01-03", "120-2": "2028-01-01"}
    items = [(1, "2027-01-03"), (2, "2027-02-20")]
    assert select_targets(items, 0, None, "2027-02-15", set(), "2027-01-03") == [1, 2]


class NoBills:
    """Congress.gov with no votes and no bills; records which vote lists were asked for."""

    def __init__(self):
        self.lists = []

    def house_votes(self, number, session):
        self.lists.append(f"{number}-{session}")
        return iter([(0, Fetched(url="u", text='{"houseRollCallVotes": []}'))])

    def member(self, bioguide):
        return Fetched(url="u", text="{}")

    def sponsored(self, bioguide):
        return iter([])

    cosponsored = sponsored


class Voteview119Only:
    def fetch(self, kind, number):
        if number != 119:
            raise HttpError("HTTP 404", 404, "u")
        return Fetched(url="u", text=fixture_text("voteview", f"S119_{kind.split('_')[1]}.csv"))


def test_both_congresses_are_fetched_and_a_late_senate_source_is_not_a_failure(conn, ready, monkeypatch):
    on(monkeypatch, 2027, 1, 16)
    cg = NoBills()
    result = run_ingest(conn, ready, Sources(None, cg, None, Voteview119Only()), now=datetime(2027, 1, 16, 9, tzinfo=UTC))
    assert result.status == "ok" and result.unpublished == ["120th Congress Senate votes"]
    assert cg.lists == ["119-1", "119-2", "120-1", "120-2"]
    db.set_sync(conn, "ingest_attempt:senate", "unpublished", "2027-01-16T09:00:00Z")
    warn = lambda *d: DigestBuilder(conn, ready, analyze.week_containing(date(*d), TZ)).stale_warnings()  # noqa: E731
    assert "120th Congress aren't published yet" in warn(2027, 1, 6)[0]
    assert warn(2025, 11, 12) == []

    cg.lists.clear()
    on(monkeypatch, 2027, 6, 1)
    run_ingest(conn, ready, Sources(None, cg, None, Voteview119Only()), now=datetime(2027, 6, 1, tzinfo=UTC))
    assert cg.lists == ["120-1", "120-2"]  # the old Congress is done


def test_web_app_after_the_rollover(cfg, lists, monkeypatch):
    from fastapi.testclient import TestClient

    from tracker.web.app import create_app

    headers = {"X-Tracker-Client": "test"}
    app = create_app(cfg, allowed_hosts=["testserver"], start_scheduler=False)
    state = app.state.tracker
    with TestClient(app) as client, closing(state.conn()) as conn:
        refresh(conn, state.settings)
        for kind in ("rollcalls", "votes", "members"):
            db.store_raw(conn, "voteview", f"voteview_{kind}", "S119", fixture_text("voteview", f"S119_{kind}.csv"))
        pipeline.normalize(conn, state.settings)
        stale_form = client.get("/api/config").json()["values"]

        on(monkeypatch, 2027, 1, 12)
        monkeypatch.setattr(analyze, "last_full_week", lambda tz, now=None: analyze.week_containing(date(2027, 1, 6), tz))
        lists.leave("D000197")
        lists.join(entry(NEW_REP, "Rep", rep("2027-01-03", "2029-01-03")))
        refresh(conn, load_settings(cfg))  # as the CLI would, in another process
        pipeline.normalize(conn, state.settings)

        assert client.get("/api/status").json()["congress"] == 120
        weeks = client.get("/api/weeks").json()
        assert (weeks["first"], weeks["last"]) == ("2024-12-30", "2027-01-04")
        assert [w["congress"] for w in weeks["weeks"][:3]] == [120, 120, 119]
        names = lambda week: [m["name"] for m in client.get(f"/api/digest/{week}").json()["digest"]["members"]]  # noqa: E731
        assert names("2025-11-10")[0] == "Diana DeGette" and names("2027-01-04")[0] == "New Rep"

        m = client.get("/api/members").json()
        assert m["missing"] == [] and m["former"] == [{
            "bioguide": "D000197", "name": "Diana DeGette", "chamber": "house", "seat": "CO-1",
            "left": "Jan 3, 2027", "successor": "New Rep"}]
        # A settings form opened before the change can't undo it (the UI leaves members out).
        del stale_form["members"]
        assert client.put("/api/config", json={"values": stale_form}, headers=headers).status_code == 200
        assert load_settings(cfg).members.tracked[0] == NEW_REP
        # Former members can be dropped from past weeks.
        r = client.put("/api/members", json={"tracked": m["tracked"], "former": []}, headers=headers).json()
        assert r["former"] == [] and names("2025-11-10")[0] != "Diana DeGette"
