"""FastAPI app: a JSON API under /api, plus the React UI built into ./static.

The app is meant for one person on localhost and has no login. Two guards keep other
websites open in the same browser from driving it:
- TrustedHostMiddleware rejects requests whose Host is not localhost (DNS rebinding).
- Every POST/PUT/PATCH/DELETE to /api must carry an X-Tracker-Client header, which a
  cross-site page cannot send without a CORS preflight that this app never approves.
"""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import tempfile
import threading
from contextlib import asynccontextmanager, closing
from datetime import date, timedelta
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ValidationError
from starlette.background import BackgroundTask
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .. import analyze, backup, congress, db, pipeline
from ..analyze import last_name
from ..config import EmailConfig, MembersConfig, Settings, email_problems, load_settings
from ..config_store import config_lock, save_settings
from ..logs import configure_logging
from ..render import DigestBuilder, fmt_date, render_digest
from ..sources import census
from ..sources.http import HttpClient, HttpError
from ..sources.legislators import Crosswalk, CrosswalkError, Person
from ..succession import holder, seat_key, stored_terms
from ..summarize import pending_summaries
from .jobs import Job, JobRunner
from .scheduler import Scheduler

STATIC_DIR = Path(__file__).parent / "static"
CLIENT_HEADER = "x-tracker-client"
MUTATING = {"POST", "PUT", "PATCH", "DELETE"}


class UIFiles(StaticFiles):
    """Serve the built UI. index.html is revalidated on every load so a rebuilt UI shows up at
    once; the hashed files under assets/ never change and can be cached for good."""

    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        if path.startswith("assets/"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "no-cache"
        return response


log = logging.getLogger(__name__)


class AppState:
    def __init__(self, config_path: Path):
        self.config_path = config_path
        self._settings = load_settings(config_path)
        self._stamp = self._file_stamp()
        self.runner = JobRunner(lambda: self.settings)
        self.analyze_lock = threading.Lock()
        self.auto_summarized: set[str] = set()
        self._crosswalk: tuple[str, Crosswalk] | None = None

    def _file_stamp(self) -> tuple[int, int] | None:
        try:
            st = self.config_path.stat()
        except OSError:
            return None
        return st.st_mtime_ns, st.st_size

    @property
    def settings(self) -> Settings:
        """Reloaded when config.toml changes: a job, or the CLI, updates it when a seat changes hands."""
        stamp = self._file_stamp()
        if stamp and stamp != self._stamp:
            try:
                self.reload()
            except (OSError, ValueError) as e:  # e.g. an unfinished hand edit
                self._stamp = stamp
                log.error("config.toml can't be read; keeping the settings already loaded: %s", e)
        return self._settings

    def reload(self) -> Settings:
        stamp = self._file_stamp()
        self._settings = load_settings(self.config_path)
        self._stamp = stamp
        return self._settings

    def conn(self) -> sqlite3.Connection:
        conn = db.connect(self.settings.storage.db_path)
        db.init_db(conn)
        return conn

    def current_crosswalk(self, conn: sqlite3.Connection) -> Crosswalk:
        """Current members only (cheap to parse), cached until the stored file changes."""
        row = db.get_raw(conn, "legislators", "legislators_current", "current")
        if row is None:
            raise HTTPException(409, "No member list yet. Run “Fetch member list” or an update on the Admin tab.")
        if self._crosswalk is None or self._crosswalk[0] != row["payload_hash"]:
            self._crosswalk = (row["payload_hash"], Crosswalk.from_json(row["payload"]))
        return self._crosswalk[1]


# --- helpers ----------------------------------------------------------------------


def week_range(conn: sqlite3.Connection, s: Settings) -> tuple[date, date]:
    """Mondays of the first week of the earliest Congress with votes stored, and of the last full week."""
    tz = s.digest.timezone
    first = analyze.week_containing(congress.start(congress.first_stored(conn)), tz).start
    last = analyze.last_full_week(tz).start
    return first, max(first, last)


def parse_week(conn: sqlite3.Connection, s: Settings, week: str) -> analyze.Period:
    try:
        d = date.fromisoformat(week)
    except ValueError:
        raise HTTPException(400, f"Invalid week {week!r}; use YYYY-MM-DD.") from None
    period = analyze.week_containing(d, s.digest.timezone)
    first, last = week_range(conn, s)
    if not first <= period.start <= last:
        raise HTTPException(400, f"Week must be between {first} and {last}.")
    return period


def week_info(p: analyze.Period) -> dict:
    return {
        "start": p.start.isoformat(),
        "end": p.end.isoformat(),
        "label": f"{fmt_date(p.start)} – {fmt_date(p.end)}",
        "congress": congress.number_on(p.end),
    }


def person_dict(p: Person) -> dict:
    return {
        "bioguide": p.bioguide,
        "lis": p.lis,
        "name": p.name,
        "chamber": p.chamber,
        "state": p.state,
        "district": p.district,
        "party": p.party,
        "caucus": p.caucus,
    }


def secrets_status(s: Settings) -> dict[str, bool]:
    return {
        "CONGRESS_GOV_API_KEY": bool(s.secrets.congress_gov_api_key),
        "ANTHROPIC_API_KEY": bool(s.secrets.anthropic_api_key),
        "SMTP_PASSWORD": bool(s.secrets.smtp_password),
        "DROPBOX_APP_KEY": bool(s.secrets.dropbox_app_key),
        "DROPBOX_REFRESH_TOKEN": bool(s.secrets.dropbox_refresh_token),
    }


def validation_detail(e: ValidationError) -> list[dict]:
    """pydantic errors as [{"loc", "msg"}], with field paths that match the settings form."""
    out = []
    for err in e.errors():
        msg = err["msg"].removeprefix("Value error, ")
        loc = [str(x) for x in err["loc"] if not str(x).startswith("function-")]
        out.append({"loc": loc, "msg": msg})
    return out


# --- jobs ---------------------------------------------------------------------------


def submit_summarize(state: AppState, period: analyze.Period) -> Job:
    return state.runner.submit(
        "summarize",
        f"Summarize bills for week of {fmt_date(period.start)}",
        lambda conn, s: pipeline.summarize_week(conn, s, period),
        key=f"summarize:{period.start.isoformat()}",
    )


def submit_refresh_members(state: AppState, bioguides: list[str]) -> Job | None:
    if not bioguides:
        return None
    return state.runner.submit(
        "refresh-members",
        f"Fetch sponsorships for {', '.join(bioguides)}",
        lambda conn, s: pipeline.refresh_members(conn, s, bioguides),
        key=f"refresh-members:{','.join(sorted(bioguides))}",
    )


def submit_backup(state: AppState, label: str = "Back up to Dropbox") -> Job:
    def run(conn: sqlite3.Connection, s: Settings) -> dict:
        work = Path(tempfile.mkdtemp(prefix="tracker-backup-"))
        try:
            with pipeline.logged_run(conn, "backup") as result:
                result["stats"] = backup.to_dropbox(conn, s, state.config_path, work)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        return {**result, "message": f"Uploaded {result['stats']['path']}"}

    return state.runner.submit("backup", label, run, key="backup")


def submit_restore(state: AppState, r: backup.Restore, work: Path) -> Job:
    """Restore as a job, so it never overlaps a pipeline stage. Not a logged_run: the run_log row
    it opened would be overwritten by the restore, so the row is written afterwards."""

    def run(conn: sqlite3.Connection, s: Settings) -> dict:
        try:
            with state.analyze_lock:
                stats = backup.restore(conn, r, state.config_path, Path(s.storage.db_path))
        finally:
            shutil.rmtree(work, ignore_errors=True)
        db.finish_run(conn, db.start_run(conn, "restore"), "ok", stats)
        state.reload()
        state._crosswalk = None
        state.auto_summarized.clear()
        return {"status": "ok", "stats": stats, "message": f"Restored the backup made {stats['restored_from']}."}

    return state.runner.submit("restore", f"Restore backup from {r.manifest.get('created_at')}", run, key="restore")


def update_job(since: date | None):
    """Job function: ingest (optionally backfilling from `since`), then normalize."""
    return lambda conn, s: _update(conn, s, since)


def _update(conn: sqlite3.Connection, s: Settings, since: date | None) -> dict:
    try:
        run = pipeline.ingest(conn, s, since=since)
    except pipeline.StageFailed as e:
        run = {"status": "failed", "stats": {"ingest_error": str(e)}}
    norm = pipeline.normalize(conn, s)
    status = "ok" if run["status"] == "ok" and norm["status"] == "ok" else "partial"
    return {"status": status, "stats": {"ingest": run["stats"], "normalize": norm["stats"]}}


def _crosswalk_job(conn: sqlite3.Connection, s: Settings) -> dict:
    from datetime import UTC, datetime

    from ..ingest import IngestResult, ensure_crosswalk
    from ..sources.http import HttpClient

    http = HttpClient(s.http.user_agent, s.http.min_interval_seconds, s.http.timeout_seconds, s.http.max_attempts)
    try:
        result = IngestResult()
        ensure_crosswalk(conn, s, http, result, datetime.now(UTC), force=True)
        return {"status": "ok", "stats": result.as_dict()}
    finally:
        http.close()


# --- request models -------------------------------------------------------------------


class MembersIn(BaseModel):
    tracked: list[str]
    former: list[str] | None = None  # to stop showing some of them; leave out to keep all


class ConfigIn(BaseModel):
    values: dict


class JobIn(BaseModel):
    kind: Literal["update", "ingest", "normalize", "summarize", "crosswalk"]
    week: str | None = None
    since: str | None = None
    all_records: bool = False


# --- app ------------------------------------------------------------------------------


def normalize_base_path(value: str | None) -> str:
    """'tracker', '/tracker/' -> '/tracker'; '', '/' or None -> '' (served at the root)."""
    value = (value or "").strip().strip("/")
    return f"/{value}" if value else ""


def allowed_hosts_from_env() -> list[str]:
    """TRACKER_ALLOWED_HOSTS (comma-separated; '*' allows any), always plus localhost for health checks."""
    extra = [h.strip() for h in os.environ.get("TRACKER_ALLOWED_HOSTS", "").split(",") if h.strip()]
    return sorted({"127.0.0.1", "localhost", *extra})


def create_app(
    config_path: Path | str | None = None,
    allowed_hosts: list[str] | None = None,
    start_scheduler: bool = True,
    base_path: str | None = None,
) -> FastAPI:
    """The web app. With a base path (default: the API_PATH environment variable), everything is
    served under it, e.g. /tracker/ and /tracker/api/..., for hosting behind a reverse proxy."""
    path = Path(config_path or os.environ.get("TRACKER_CONFIG", "config.toml")).resolve()
    hosts = allowed_hosts or allowed_hosts_from_env()
    prefix = normalize_base_path(os.environ.get("API_PATH") if base_path is None else base_path)
    state = AppState(path)
    configure_logging(state.settings)

    scheduler = Scheduler(state)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if start_scheduler:
            scheduler.start()
        yield
        scheduler.stop()
        state.runner.shutdown()

    # Under a base path the app is mounted inside an outer app, and only the outermost app's
    # lifespan runs, so the scheduler and job runner are started from whichever is on top.
    app = FastAPI(title="Legislator Vote Tracker", lifespan=None if prefix else lifespan)
    app.state.tracker = state
    app.state.scheduler = scheduler
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)

    @app.exception_handler(sqlite3.OperationalError)
    async def database_busy(request: Request, exc: sqlite3.OperationalError):
        if "locked" in str(exc) or "busy" in str(exc):
            return JSONResponse(
                {"detail": "The database is busy with a background job. Try again in a moment."},
                status_code=503,
                headers={"Retry-After": "5"},
            )
        raise exc

    @app.middleware("http")
    async def require_client_header(request: Request, call_next):
        # The path relative to where the app is mounted, so the check holds under a base path too.
        local = request.scope["path"].removeprefix(request.scope.get("root_path", "")) or "/"
        if request.method in MUTATING and local.startswith("/api/") and not request.headers.get(CLIENT_HEADER):
            return JSONResponse({"detail": f"Missing {CLIENT_HEADER} header."}, status_code=403)
        return await call_next(request)

    # --- status and weeks ---------------------------------------------------

    @app.get("/api/status")
    def status() -> dict:
        s = state.settings
        with closing(state.conn()) as conn:
            first, last = week_range(conn, s)
            stale = DigestBuilder(conn, s, analyze.week_containing(last, s.digest.timezone)).stale_warnings()
            counts = {
                r["chamber"]: {"votes": r["n"], "latest": r["latest"]}
                for r in conn.execute("SELECT chamber, COUNT(*) n, MAX(vote_date) latest FROM vote_event GROUP BY chamber")
            }
            has_crosswalk = db.get_raw(conn, "legislators", "legislators_current", "current") is not None
            schedule = {**scheduler.describe(conn), "running": start_scheduler}
        return {
            "config_path": str(state.config_path),
            "db_path": str(s.storage.db_path),
            "congress": congress.current(),
            "provider": f"{s.llm.provider}:{s.llm.model}",
            "email_enabled": s.email.enabled,
            "secrets": secrets_status(s),
            "stale": stale,
            "votes": counts,
            "has_crosswalk": has_crosswalk,
            "busy": not state.runner.idle(),
            "weeks": {"first": first.isoformat(), "last": last.isoformat()},
            "schedule": schedule,
        }

    @app.get("/api/weeks")
    def weeks() -> dict:
        s = state.settings
        with closing(state.conn()) as conn:
            first, last = week_range(conn, s)
        out, d = [], last
        while d >= first:
            out.append(week_info(analyze.week_containing(d, s.digest.timezone)))
            d -= timedelta(days=7)
        return {"default": last.isoformat(), "first": first.isoformat(), "last": last.isoformat(), "weeks": out}

    # --- digest ---------------------------------------------------------------

    def requested_period(week: str) -> analyze.Period:
        with closing(state.conn()) as conn:
            return parse_week(conn, state.settings, week)

    def analyzed_digest(period: analyze.Period) -> tuple[dict, list[int], bool]:
        s = state.settings
        with closing(state.conn()) as conn:
            with state.analyze_lock:
                reanalyzed = pipeline.analyze_if_stale(conn, s, period)
            ctx = DigestBuilder(conn, s, period).build()
            pending = pending_summaries(conn, period, s)
        return ctx, pending, reanalyzed

    @app.get("/api/digest/{week}")
    def digest(week: str) -> dict:
        s = state.settings
        period = requested_period(week)
        ctx, pending, reanalyzed = analyzed_digest(period)
        key = f"summarize:{period.start.isoformat()}"
        # The week being viewed comes first: summaries for other weeks that have not started yet
        # are dropped (a running one finishes), and are queued again when those weeks are opened.
        for dropped in state.runner.cancel_queued(lambda j: j.kind == "summarize" and j.key != key):
            week_start = (dropped.key or "").removeprefix("summarize:")
            state.auto_summarized = {k for k in state.auto_summarized if not k.startswith(f"{week_start}:")}
        job = state.runner.find(key)
        # Start summaries automatically once per week and model; after that, the user retries.
        auto_key = f"{period.start}:{s.llm.provider}:{s.llm.model}:{s.llm.prompt_version}"
        if pending and (job is None or not job.active) and auto_key not in state.auto_summarized:
            state.auto_summarized.add(auto_key)
            job = submit_summarize(state, period)
        ahead = state.runner.running() if job is not None and job.status == "queued" else None
        return {
            "week": week_info(period),
            "digest": ctx,
            "reanalyzed": reanalyzed,
            "summaries": {
                "pending": len(pending),
                "job": job.as_dict() if job else None,
                "waiting_for": ahead.label if ahead else None,
            },
        }

    @app.get("/api/digest/{week}/email", response_class=HTMLResponse)
    def digest_email(week: str) -> HTMLResponse:
        s = state.settings
        period = requested_period(week)
        with closing(state.conn()) as conn:
            with state.analyze_lock:
                pipeline.analyze_if_stale(conn, s, period)
            _, html = render_digest(conn, s, period)
        return HTMLResponse(html)

    @app.post("/api/digest/{week}/summarize")
    def digest_summarize(week: str) -> dict:
        period = requested_period(week)
        return submit_summarize(state, period).as_dict()

    @app.post("/api/digest/{week}/send")
    def digest_send(week: str) -> dict:
        s = state.settings
        period = requested_period(week)
        if not s.email.enabled:
            raise HTTPException(409, "Email is disabled. Enable it on the Admin tab first.")
        if problems := email_problems(s.email):
            raise HTTPException(409, "Email settings are incomplete: " + "; ".join(
                f"{p['loc'][-1]} {p['msg']}" for p in problems))
        if not s.secrets.smtp_password:
            raise HTTPException(409, "SMTP_PASSWORD is not set in the server's environment.")
        if not s.members.tracked:
            raise HTTPException(409, "No members are selected. Choose them on the Members tab first.")
        def send(conn: sqlite3.Connection, st: Settings) -> dict:
            with state.analyze_lock:
                pipeline.analyze_if_stale(conn, st, period)
            return pipeline.digest_week(conn, st, period, send=True)

        job = state.runner.submit(
            "send",
            f"Email digest for week of {fmt_date(period.start)} to {s.email.to_addr}",
            send,
            key=f"send:{period.start.isoformat()}",
        )
        return job.as_dict()

    # --- members --------------------------------------------------------------

    @app.get("/api/legislators")
    def legislators() -> dict:
        with closing(state.conn()) as conn:
            xw = state.current_crosswalk(conn)
        people = sorted(
            xw.current.values(),
            key=lambda p: (
                p.state,
                p.chamber != "senate",
                int(p.district) if p.district and p.district.isdigit() else 0,
                last_name(p.name),
            ),
        )
        return {"legislators": [person_dict(p) for p in people]}

    def members_payload(s: Settings, conn: sqlite3.Connection) -> dict:
        xw = state.current_crosswalk(conn)
        resolved, missing = [], []
        for b in s.members.tracked:
            p = xw.current.get(b)
            if p:
                resolved.append(person_dict(p))
            else:
                missing.append(b)
        former = []
        for b in s.members.former:
            row = conn.execute("SELECT name FROM legislator WHERE bioguide_id=?", (b,)).fetchone()
            terms = stored_terms(conn, b)
            entry = {"bioguide": b, "name": row["name"] if row else b, "chamber": None, "seat": None, "left": None,
                     "successor": None}
            if terms:
                t = terms[-1]
                next_up = holder(xw, seat_key(t))
                entry |= {"chamber": t.chamber, "seat": f"{t.state}-{t.district}" if t.district else t.state,
                          "left": fmt_date(date.fromisoformat(t.end)), "successor": next_up.name if next_up else None}
            former.append(entry)
        return {"tracked": s.members.tracked, "members": resolved, "missing": missing, "former": former}

    @app.get("/api/members")
    def get_members() -> dict:
        with closing(state.conn()) as conn:
            return members_payload(state.settings, conn)

    def save_and_apply(new: Settings, old: Settings) -> Job | None:
        """Persist settings, reload them, and react to a change in tracked members."""
        save_settings(state.config_path, new)
        s = state.reload()
        added = [b for b in s.members.tracked if b not in old.members.tracked]
        if s.members != old.members:
            with closing(state.conn()) as conn:
                pipeline.apply_tracked(conn, s)
        return submit_refresh_members(state, added) if added and s.secrets.congress_gov_api_key else None

    @app.put("/api/members")
    def put_members(body: MembersIn) -> dict:
        with config_lock:
            return _put_members(body)

    def _put_members(body: MembersIn) -> dict:
        old = state.settings
        try:
            tracked = MembersConfig(tracked=body.tracked).tracked
            keep = old.members.former if body.former is None else MembersConfig(former=body.former).former
        except ValidationError as e:
            raise HTTPException(422, validation_detail(e)) from None
        if not tracked:
            raise HTTPException(422, "Select at least one member.")
        with closing(state.conn()) as conn:
            xw = state.current_crosswalk(conn)
            try:
                for b in tracked:
                    if b not in old.members.tracked:  # one who just left stays until their seat is filled
                        xw.resolve(b)
            except CrosswalkError as e:
                raise HTTPException(422, str(e)) from None
        data = old.model_dump(mode="json")
        data["members"]["tracked"] = tracked
        data["members"]["former"] = [b for b in old.members.former if b in keep and b not in tracked]
        job = save_and_apply(Settings.model_validate(data), old)
        with closing(state.conn()) as conn:
            payload = members_payload(state.settings, conn)
        return {**payload, "job": job.as_dict() if job else None}

    @app.get("/api/locate")
    def locate(lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180)) -> dict:
        """The state and congressional district at the browser's location, from the Census geocoder."""
        s = state.settings
        http = HttpClient(s.http.user_agent, s.http.min_interval_seconds, s.http.timeout_seconds, s.http.max_attempts)
        try:
            loc = census.locate(http, lat, lon, congress.current())
        except HttpError as e:
            raise HTTPException(502, f"The Census geocoder did not answer: {e}") from None
        finally:
            http.close()
        if loc is None:
            raise HTTPException(404, "That location is not in a US state or territory.")
        return {"state": loc.state, "state_name": loc.state_name, "district": loc.district}

    # --- config ---------------------------------------------------------------

    def config_payload() -> dict:
        s = state.settings
        return {
            "path": str(state.config_path),
            "values": s.model_dump(mode="json", exclude={"secrets"}),
            "schema": Settings.model_json_schema(),
            "secrets": secrets_status(s),
        }

    @app.get("/api/config")
    def get_config() -> dict:
        return config_payload()

    def check_values(values: dict) -> tuple[Settings | None, list[dict]]:
        """Everything that must hold before settings are saved: the config model's own rules,
        email readiness, and tracked members that resolve to current members of Congress."""
        # The Admin form leaves members out: they are chosen on the Members tab, and a form opened
        # before a seat changed hands must not bring back the member who left.
        members = {**state.settings.members.model_dump(), **(values.get("members") or {})}
        values = {**values, "members": members}
        try:
            new = Settings.model_validate(values)
        except ValidationError as e:
            errors = validation_detail(e)
            try:  # still report email readiness, so every problem shows at once
                errors += email_problems(EmailConfig.model_validate(values.get("email") or {}))
            except ValidationError:
                pass  # the email section's own errors are already listed
            return None, errors
        errors = email_problems(new.email)
        if new.members.tracked != state.settings.members.tracked:
            with closing(state.conn()) as conn:
                xw = state.current_crosswalk(conn)
                for b in new.members.tracked:
                    try:
                        xw.resolve(b)
                    except CrosswalkError as e:
                        errors.append({"loc": ["members", "tracked"], "msg": str(e)})
        return new, errors

    @app.post("/api/config/validate")
    def validate_config(body: ConfigIn) -> dict:
        """Check settings without saving them; the Admin tab calls this as you type."""
        return {"errors": check_values(body.values)[1]}

    @app.put("/api/config")
    def put_config(body: ConfigIn) -> dict:
        with config_lock:
            return _put_config(body)

    def _put_config(body: ConfigIn) -> dict:
        old = state.settings
        new, errors = check_values(body.values)
        if errors or new is None:
            raise HTTPException(422, errors)
        job = save_and_apply(new, old)
        return {**config_payload(), "job": job.as_dict() if job else None}

    # --- jobs -----------------------------------------------------------------

    @app.get("/api/jobs")
    def list_jobs() -> dict:
        with closing(state.conn()) as conn:
            runs = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, command, started_at, finished_at, status, stats_json FROM run_log ORDER BY id DESC LIMIT 30"
                )
            ]
        return {"jobs": [j.as_dict() for j in state.runner.jobs()], "runs": runs}

    @app.post("/api/jobs")
    def create_job(body: JobIn) -> dict:
        s = state.settings
        since = None
        if body.since:
            try:
                since = date.fromisoformat(body.since)
            except ValueError:
                raise HTTPException(400, "since must be YYYY-MM-DD") from None
        if body.kind in ("update", "ingest") and not s.secrets.congress_gov_api_key:
            raise HTTPException(409, "CONGRESS_GOV_API_KEY is not set in the server's environment.")
        if body.kind == "update":
            job = state.runner.submit(
                "update", "Fetch new data and normalize" + (f" (backfill from {since})" if since else ""),
                update_job(since), key="update",
            )
        elif body.kind == "ingest":
            job = state.runner.submit("ingest", "Fetch new data", lambda conn, st: pipeline.ingest(conn, st, since=since), key="update")
        elif body.kind == "normalize":
            job = state.runner.submit(
                "normalize", "Normalize" + (" (all records)" if body.all_records else ""),
                lambda conn, st: pipeline.normalize(conn, st, body.all_records), key="normalize",
            )
        elif body.kind == "crosswalk":
            job = state.runner.submit("crosswalk", "Fetch member list (congress-legislators)", _crosswalk_job, key="crosswalk")
        else:
            if not body.week:
                raise HTTPException(400, "summarize needs a week")
            job = submit_summarize(state, requested_period(body.week))
        return job.as_dict()

    # --- backup ---------------------------------------------------------------

    @app.get("/api/backup/export")
    def export_backup() -> FileResponse:
        """Download every setting and all data as one zip (no secrets)."""
        work = Path(tempfile.mkdtemp(prefix="tracker-export-"))
        name = backup.archive_name()
        try:
            with closing(state.conn()) as conn:
                backup.create_archive(conn, state.config_path, work / name)
        except BaseException:
            shutil.rmtree(work, ignore_errors=True)
            raise
        return FileResponse(
            work / name, media_type="application/zip", filename=name,
            background=BackgroundTask(shutil.rmtree, work, ignore_errors=True),
        )

    @app.post("/api/backup/import")
    async def import_backup(request: Request) -> dict:
        """Upload a backup zip as the request body. It is checked here; the restore itself runs as
        a job, after any job already running."""
        current = state.runner.find("restore")
        if current is not None and current.active:
            raise HTTPException(409, "A restore is already queued or running.")
        work = Path(tempfile.mkdtemp(prefix="tracker-restore-"))
        try:
            upload = work / "upload.zip"
            with upload.open("wb") as f:
                async for chunk in request.stream():
                    f.write(chunk)
            r = await run_in_threadpool(backup.open_archive, upload, work, state.config_path)
            upload.unlink()
        except backup.BackupError as e:
            shutil.rmtree(work, ignore_errors=True)
            raise HTTPException(422, str(e)) from None
        except BaseException:
            shutil.rmtree(work, ignore_errors=True)
            raise
        return {"job": submit_restore(state, r, work).as_dict(), "backup": r.manifest}

    @app.post("/api/backup/dropbox")
    def backup_now() -> dict:
        if not state.settings.secrets.dropbox_ready:
            raise HTTPException(409, "DROPBOX_APP_KEY and DROPBOX_REFRESH_TOKEN must be set in the server's environment.")
        return submit_backup(state).as_dict()

    # --- UI -------------------------------------------------------------------

    if (STATIC_DIR / "index.html").exists():
        app.mount("/", UIFiles(directory=STATIC_DIR, html=True), name="ui")
    else:

        @app.get("/", response_class=HTMLResponse)
        def ui_missing() -> str:
            return (
                "<!doctype html><title>Vote Tracker</title><body style='font-family:sans-serif;padding:2rem'>"
                "<h1>The web UI has not been built</h1><p>Run <code>npm --prefix frontend install</code> and "
                "<code>npm --prefix frontend run build</code>, then restart <code>tracker serve</code>. "
                "The API is available under <a href='docs'>docs</a>.</p></body>"
            )

    if not prefix:
        return app

    outer = FastAPI(title="Legislator Vote Tracker", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    outer.state.tracker = state
    outer.state.scheduler = scheduler
    outer.state.base_path = prefix
    outer.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)

    @outer.get(prefix, include_in_schema=False)
    def add_trailing_slash() -> RedirectResponse:
        # The UI uses relative URLs, which only resolve under the prefix with a trailing slash.
        return RedirectResponse(f"{prefix}/", status_code=307)

    outer.mount(prefix, app)
    # Also answer at the root, for proxies configured to strip the prefix before forwarding.
    outer.mount("/", app)
    return outer
