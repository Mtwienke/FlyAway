import asyncio
import fcntl
import gzip
import json
import logging
import os
from contextlib import asynccontextmanager, suppress
from datetime import date, datetime
from itertools import islice
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Query as Param, Response
from pydantic import BaseModel, ConfigDict, Field

from .browser_provider import FastFlightsPlaywright
from .config import Code, Profile, load_config
from .fast_flights_provider import FastFlights
from .models import Provider, Query
from .report import TERMINAL, coverage, job_scope, job_targets, results
from .runner import worker
from .search import departure_days, plan
from .store import Store, utcnow


class JobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile: str = "default"
    source: Literal["manual", "schedule"] = "manual"
    max_requests: int | None = Field(default=None, ge=1, le=200)
    mode: Literal["prioritized", "comprehensive"] | None = None


class DailyJobRequest(BaseModel, extra="forbid"):
    profile: str


class SearchTarget(BaseModel, frozen=True, extra="forbid"):
    origin: Code
    destination: Code
    day: date


class TargetedJobRequest(BaseModel, extra="forbid"):
    profile: str
    targets: list[SearchTarget] = Field(min_length=1, max_length=200)
    max_concurrent: int = Field(default=1, ge=1, le=5)
    min_interval_seconds: float = Field(default=2, ge=0, le=600)
    max_seconds: int = Field(default=300, ge=1, le=3600)


def create_app(
    config_dir: Path, database: Path, provider: Provider | None = None, default_profile: str | None = None,
) -> FastAPI:
    store = Store(database)
    provider = provider or FastFlights()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        config, airports = load_config(config_dir)
        if default_profile is not None:
            if default_profile not in config.profiles:
                raise ValueError(f"Unknown default profile: {default_profile}")
            config.default_profile = default_profile
        database.parent.mkdir(parents=True, exist_ok=True)
        with database.with_suffix(".lock").open("a") as lockfile:
            try:
                fcntl.flock(lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise RuntimeError("FlyAway needs exactly one process per SQLite file") from error
            store.initialize(config, airports)
            store.recover()
            store.prune(config.retention)
            app.state.config = config
            app.state.airports = airports
            app.state.wake = asyncio.Event()
            task = asyncio.create_task(worker(store, provider, app.state.wake, config.retention.raw_days > 0))
            try:
                yield
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
                store.recover()

    app = FastAPI(title="FlyAway", version="1.0", lifespan=lifespan)

    def find_profile(name: str):
        config = app.state.config
        resolved = config.default_profile if name == "default" else name
        if resolved not in config.profiles:
            raise HTTPException(404, "Unknown search profile")
        return resolved, config.profiles[resolved]

    def find_job(job_id: str):
        job = store.job(job_id)
        if job is None:
            raise HTTPException(404, "Unknown or expired job")
        return job

    @app.get("/health")
    def health():
        return {"status": "ok", "provider": provider.identifier}

    @app.get("/provider")
    def capabilities():
        return {"id": provider.identifier, "capabilities": provider.get_provider_capabilities()}

    @app.get("/profiles/{name}")
    def profile_info(name: str):
        profile_id, profile = find_profile(name)
        return {
            "id": profile_id, "profile": profile,
            "schedule": app.state.config.default_schedule,
            "origins": profile.origins.resolve(app.state.airports),
            "destinations": profile.destinations.resolve(app.state.airports),
        }

    def job_snapshot(profile: Profile) -> dict:
        config = app.state.config
        return {
            "profile": profile.model_dump(mode="json"),
            "origins": profile.origins.resolve(app.state.airports),
            "destinations": profile.destinations.resolve(app.state.airports),
            "timezone": config.default_schedule.timezone,
            "as_of": utcnow().astimezone(ZoneInfo(profile.departure_timezone)).date().isoformat(),
        }

    def enqueue(profile_id: str, snapshot: dict, source: str, *, daily_since: datetime | None = None):
        store.prune(app.state.config.retention)
        job_id, created, reuse_reason = store.start_job(
            profile_id, provider.identifier, snapshot, source, daily_since=daily_since,
        )
        app.state.wake.set()
        return {"id": job_id, "created": created, "reuse_reason": reuse_reason}

    @app.post("/jobs", status_code=202)
    async def start_job(request: JobRequest):
        profile_id, profile = find_profile(request.profile)
        snapshot = job_snapshot(profile)
        settings = snapshot["profile"]["search"]
        if request.max_requests is not None:
            settings["max_requests"] = min(settings["max_requests"], request.max_requests)
        if request.mode is not None:
            settings["mode"] = request.mode
        return enqueue(profile_id, snapshot, request.source)

    @app.post("/jobs/daily", status_code=202)
    async def start_daily_job(request: DailyJobRequest):
        profile_id, profile = find_profile(request.profile)
        schedule = app.state.config.default_schedule
        if not schedule.catch_up:
            raise HTTPException(409, "Daily catch-up is not enabled")
        daily_time = schedule.daily_time
        assert daily_time is not None
        local_now = utcnow().astimezone(ZoneInfo(schedule.timezone))
        snapshot = job_snapshot(profile)
        if local_now.time() < daily_time:
            return {"id": None, "created": False, "reuse_reason": "not_due"}
        if date.fromisoformat(snapshot["as_of"]) > profile.date_through:
            return {"id": None, "created": False, "reuse_reason": "expired"}
        if store.pause(provider.identifier) is not None:
            return {"id": None, "created": False, "reuse_reason": "provider_paused"}
        midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        return enqueue(profile_id, snapshot, "schedule", daily_since=midnight)

    @app.post("/jobs/targeted", status_code=202)
    async def start_targeted_job(request: TargetedJobRequest):
        profile_id, profile = find_profile(request.profile)
        snapshot = job_snapshot(profile)
        origins, destinations = set(snapshot["origins"]), set(snapshot["destinations"])
        first = max(profile.date_from, date.fromisoformat(snapshot["as_of"]))
        if len(set(request.targets)) != len(request.targets):
            raise HTTPException(422, "Targeted searches must be distinct")
        for target in request.targets:
            if (
                target.origin not in origins or target.destination not in destinations
                or not first <= target.day <= profile.date_through
            ):
                raise HTTPException(422, "Every search must be within the profile's airports and unexpired dates")
        snapshot["targets"] = [
            Query(
                **target.model_dump(), adults=profile.adults, cabin=profile.cabin,
                currency=profile.currency, language=profile.language,
            ).model_dump(mode="json")
            for target in request.targets
        ]
        snapshot["profile"]["search"].update(
            max_requests=len(request.targets), max_rechecks=0, retry_limit=0,
            max_concurrent=request.max_concurrent,
            min_interval_seconds=request.min_interval_seconds, max_seconds=request.max_seconds,
        )
        return enqueue(profile_id, snapshot, "manual")

    @app.get("/jobs")
    def recent_jobs(limit: Annotated[int, Param(ge=1, le=100)] = 20):
        with store.connect() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT id,profile,source,state,reason,created_at,finished_at FROM jobs ORDER BY created_at DESC LIMIT ?",
                (limit,),
            )]

    @app.get("/jobs/{job_id}")
    def status(job_id: str):
        job = find_job(job_id)
        return {key: job[key] for key in ("id", "state", "reason", "started_at", "finished_at")}

    @app.get("/jobs/{job_id}/result")
    def job_result(job_id: str):
        job = find_job(job_id)
        if job["state"] not in TERMINAL:
            counts, errors = coverage(store, job)
            return {"id": job_id, "status": job["state"], "coverage": counts, "errors": errors, "provisional": True}
        return results(store, job)

    @app.get("/jobs/{job_id}/queries")
    def query_progress(
        job_id: str, offset: Annotated[int, Param(ge=0)] = 0, limit: Annotated[int, Param(ge=1, le=1000)] = 100,
    ):
        job = find_job(job_id)
        profile, origins, destinations, today = job_scope(job)
        targeted = job_targets(job)
        if targeted is None:
            total = len(origins) * len(destinations) * len(departure_days(profile, today))
            planned = plan(profile, origins, destinations, today)
        else:
            total, planned = len(targeted), iter(targeted)
        progress = store.progress(job["profile"], job["provider"])
        with store.connect() as conn:
            attempts = {}
            for attempt in conn.execute(
                "SELECT id,query,kind,started_at,finished_at,state,request_sent,error,"
                "raw_gzip IS NOT NULL AS raw_available FROM attempts WHERE job=? ORDER BY id", (job_id,),
            ):
                attempts.setdefault(attempt["query"], []).append(dict(attempt))
        items = []
        for query in islice(planned, offset, offset + limit):
            key = query.key(job["provider"], job["profile"])
            history = progress.get(query)
            tried = attempts.get(key, [])
            items.append({
                "id": key, "query": query, "last_attempt": history.last_attempt if history else None,
                "last_success": history.last_success if history else None,
                "state": next((attempt["state"] for attempt in reversed(tried) if attempt["kind"] == "discovery"), "deferred"),
                "attempts": tried,
            })
        return {"total": total, "offset": offset, "items": items}

    @app.get("/jobs/{job_id}/observations")
    def observations(job_id: str, offset: Annotated[int, Param(ge=0)] = 0):
        find_job(job_id)
        with store.connect() as conn:
            rows = conn.execute(
                "SELECT o.*, a.query, a.kind, a.state, v.outcome AS recheck, v.checked_at "
                "FROM observations o JOIN attempts a ON a.id=o.attempt "
                "LEFT JOIN verifications v ON v.discovery=o.id WHERE a.job=? ORDER BY o.id LIMIT 100 OFFSET ?",
                (job_id, offset),
            ).fetchall()
            return [{**dict(row), "data": json.loads(row["data"])} for row in rows]

    @app.get("/itineraries/{itinerary}/history")
    def history(itinerary: str, offset: Annotated[int, Param(ge=0)] = 0):
        with store.connect() as conn:
            rows = conn.execute(
                "SELECT o.*, a.job, a.query, a.kind, a.state, q.data AS search_query, v.checked_at "
                "FROM observations o JOIN attempts a ON a.id=o.attempt JOIN queries q ON q.id=a.query "
                "LEFT JOIN verifications v ON v.discovery=o.id "
                "WHERE o.itinerary=? ORDER BY o.retrieved_at DESC, o.id DESC LIMIT 100 OFFSET ?", (itinerary, offset),
            ).fetchall()
            return [{**dict(row), "data": json.loads(row["data"]), "search_query": Query.model_validate_json(row["search_query"])}
                    for row in rows]

    @app.get("/attempts/{attempt}/raw")
    def raw(attempt: int):
        body = store.raw(attempt)
        if body is None:
            raise HTTPException(404, "Raw response unavailable or expired")
        # A downloadable archive, never active upstream HTML served on the app origin.
        return Response(
            gzip.compress(body), media_type="application/gzip",
            headers={"Content-Disposition": f'attachment; filename="attempt-{attempt}.gz"'},
        )

    @app.post("/jobs/{job_id}/email/claim")
    def claim_email(job_id: str):
        find_job(job_id)
        with store.connect(write=True) as conn:
            rows = conn.execute(
                "UPDATE notifications SET status='claimed' WHERE job=? AND channel='email' AND status='pending' "
                "RETURNING id,kind,payload", (job_id,),
            ).fetchall()
        if not rows:
            return {"ids": [], "text": "", "alert": False}
        ordered = sorted(rows, key=lambda row: row["kind"] == "summary")
        return {
            "ids": [row["id"] for row in ordered], "text": "\n\n".join(row["payload"] for row in ordered),
            "alert": any(row["kind"] == "verified_alert" for row in ordered),
        }

    class Delivery(BaseModel):
        status: Literal["delivered", "failed"]
        ids: list[str]

    @app.post("/jobs/{job_id}/email/outcome")
    def email_outcome(job_id: str, delivery: Delivery):
        find_job(job_id)
        with store.connect(write=True) as conn:
            conn.executemany(
                "UPDATE notifications SET status=? WHERE id=? AND job=? AND status='claimed'",
                [(delivery.status, identifier, job_id) for identifier in delivery.ids],
            )
        return {"status": delivery.status}

    return app


logging.basicConfig(level=os.getenv("FLYAWAY_LOG_LEVEL", "INFO"), format="%(message)s")
browser_bridge = os.getenv("FLYAWAY_BROWSER_BRIDGE")
app = create_app(
    Path(os.getenv("FLYAWAY_CONFIG", "config")),
    Path(os.getenv("FLYAWAY_DB", "data/flyaway.sqlite")),
    provider=FastFlightsPlaywright(browser_bridge, os.environ["FLYAWAY_BROWSER_TOKEN"]) if browser_bridge else None,
    default_profile=os.getenv("FLYAWAY_DEFAULT_PROFILE"),
)
