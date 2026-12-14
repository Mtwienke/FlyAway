import asyncio
import fcntl
import gzip
import json
import logging
import os
from contextlib import asynccontextmanager, suppress
from datetime import UTC, date, datetime, timedelta
from itertools import islice
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Query as Param, Response
from pydantic import BaseModel, ConfigDict, Field

from . import batches
from .browser_provider import FastFlightsPlaywright
from .config import Code, Profile, load_config
from .fast_flights_provider import FastFlights
from .models import Provider, Query, digest
from .monitoring import consolidated, daily_scopes
from .providers import Capability, Registry, build_registry
from .report import TERMINAL, coverage, job_scope, job_targets, planned_count, results
from .requests import usage
from .runner import worker
from .search import plan
from .store import Store, utcnow


class JobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile: str = "default"
    source: Literal["manual", "schedule"] = "manual"
    max_requests: int | None = Field(default=None, ge=1, le=200)
    mode: Literal["prioritized", "comprehensive"] | None = None


class DailyJobRequest(BaseModel, extra="forbid"):
    profile: str


class MonitorRequest(BaseModel, extra="forbid"):
    source: Literal["manual", "schedule"]
    scenario: str | None = None


class Receipt(BaseModel, extra="forbid"):
    claim: str
    status: Literal["delivered", "failed"]


class Resolution(BaseModel, extra="forbid"):
    status: Literal["delivered", "pending"]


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


async def publish_analytics(changed: asyncio.Event, database: Path, target: Path, config):
    from analytics.export import publish

    while True:
        await changed.wait()
        changed.clear()
        try:
            await asyncio.to_thread(publish, database, target, config)
        except Exception:
            logging.getLogger("flyaway").exception("Analytics export failed; keeping the last snapshot")


def create_app(
    config_dir: Path, database: Path, provider: Provider | None = None, default_profile: str | None = None,
    registry: Registry | None = None, analytics_path: Path | None = None, *, demo=None,
) -> FastAPI:
    store = demo.store if demo else Store(database)
    provider = provider or FastFlights()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        config, airports = load_config(config_dir)
        app.state.registry = registry or build_registry(config, provider)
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
            if demo:
                demo.initialize(config)
            store.prune(config.retention)
            app.state.config = config
            app.state.airports = airports
            app.state.wake = asyncio.Event()
            changed = asyncio.Event()
            app.state.changed = changed
            publisher = None
            if analytics_path:
                changed.set()
                publisher = asyncio.create_task(publish_analytics(changed, database, analytics_path, config))
            task = asyncio.create_task(worker(store, app.state.registry, app.state.wake,
                                              config.retention.raw_days > 0, changed))
            app.state.worker = task
            try:
                yield
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
                if publisher:
                    publisher.cancel()
                    with suppress(asyncio.CancelledError):
                        await publisher
                store.recover()

    app = FastAPI(title="FlyAway", version="1.0", lifespan=lifespan)

    def find_profile(name: str):
        config = app.state.config
        resolved = config.default_profile if name == "default" else name
        if resolved not in config.profiles:
            raise HTTPException(404, "Unknown search profile")
        return resolved, config.profiles[resolved].resolved(utcnow())

    def find_job(job_id: str):
        job = store.job(job_id)
        if job is None:
            raise HTTPException(404, "Unknown or expired job")
        return job

    @app.get("/health")
    def health():
        if app.state.worker.done():
            raise HTTPException(503, "Job worker is not running")
        return {"status": "ok", "provider": provider.identifier}

    @app.get("/provider")
    def capabilities():
        return {"id": provider.identifier, "capabilities": provider.get_provider_capabilities()}

    @app.get("/preflight")
    async def preflight():
        """Inspect the active configuration without submitting any fare requests."""
        from .diagnostics import inspect_profiles

        config = app.state.config
        bridge = await provider.bridge_health() if isinstance(provider, FastFlightsPlaywright) else None
        return {"bridge": bridge, "schedule": config.default_schedule,
                "profiles": inspect_profiles(config, app.state.airports, app.state.registry, provider.identifier, utcnow())}

    @app.get("/providers")
    def providers():
        response = {}
        with store.connect() as conn:
            for name, entry in app.state.registry.entries.items():
                pause = store.pause(name)
                last = conn.execute(
                    "SELECT a.state,a.finished_at,u.rate_remaining,u.rate_reset FROM request_usage u "
                    "JOIN attempts a ON a.id=u.attempt WHERE u.provider=? AND a.finished_at IS NOT NULL "
                    "ORDER BY a.finished_at DESC LIMIT 1", (name,),
                ).fetchone()
                success = conn.execute(
                    "SELECT max(a.finished_at) FROM request_usage u JOIN attempts a ON a.id=u.attempt "
                    "WHERE u.provider=? AND a.state IN ('results','empty')", (name,),
                ).fetchone()[0]
                counts = [dict(r) for r in conn.execute(
                    "SELECT mode,market,event,count(*) AS observations FROM observation_sources "
                    "WHERE provider=? GROUP BY mode,market,event", (name,),
                )]
                response[name] = {
                    "enabled": entry.enabled, "configuration_error": entry.problem,
                    "policy": entry.policy, "capabilities": sorted(entry.capabilities),
                    "details": entry.adapter.get_provider_capabilities(), "limits": entry.limits,
                    "usage": usage(conn, name, utcnow(), entry.limits), "last_success": success,
                    "pause": dict(pause) if pause else None, "last_attempt": dict(last) if last else None,
                    "health": "disabled" if not entry.enabled else "misconfigured" if entry.problem else
                              "paused" if pause else "unknown" if not last else
                              "ok" if last["state"] in {"empty", "results"} else "degraded",
                    "observation_counts": counts,
                }
        return response

    @app.get("/profiles/{name}")
    def profile_info(name: str):
        profile_id, profile = find_profile(name)
        return {
            "id": profile_id, "profile": profile,
            "schedule": app.state.config.default_schedule,
            "origins": profile.origins.resolve(app.state.airports),
            "destinations": profile.destinations.resolve(app.state.airports),
        }

    @app.get("/schedule")
    def upcoming():
        with store.connect() as conn:
            return {
                "trigger": app.state.config.default_schedule,
                "queue": [dict(row) for row in conn.execute(
                    "SELECT id,profile,provider,created_at,state,reason,json_extract(snapshot,'$.connection.retry_at') "
                    "AS retry_at FROM jobs WHERE state IN ('queued','running') "
                    "ORDER BY created_at")],
                "selected": [dict(row) for row in conn.execute(
                    "SELECT d.job,d.position,d.data,d.reason FROM decisions d JOIN jobs j ON j.id=d.job "
                    "WHERE j.state='running' AND d.shadow=0 AND d.position IS NOT NULL AND NOT EXISTS "
                    "(SELECT 1 FROM attempts a WHERE a.job=d.job AND a.query=d.query) ORDER BY d.position")],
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
        profile = Profile.model_validate(snapshot["profile"])
        submitted, skipped = [], {}
        store.prune(app.state.config.retention)
        for name in profile.providers or [provider.identifier]:
            entry = app.state.registry.entries.get(name)
            if entry is None:
                skipped[name] = "Unknown provider"
                continue
            try:
                variants = entry.validate(profile, source == "schedule")
            except ValueError as exc:
                skipped[name] = str(exc)
                continue
            if "targets" in snapshot and (variants != [{}] or profile.return_from):
                skipped[name] = "Targeted jobs require a single exact one-way variant"
                continue
            if daily_since and store.pause(name):
                skipped[name] = "provider_paused"
                continue
            scope = {**snapshot, "variants": variants, "capabilities": sorted(entry.capabilities),
                     "provider_version": entry.adapter.get_provider_capabilities().get("version"),
                     "limits": entry.limits.model_dump(mode="json")}
            if profile.search.connectivity_retry_minutes and entry.legacy and hasattr(entry.adapter, "check_connectivity"):
                today = utcnow().astimezone(ZoneInfo(snapshot["timezone"]))
                midnight = today.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
                scope["connection"] = {"until": midnight.astimezone(UTC).isoformat()}
            job_id, created, reuse_reason = store.start_job(profile_id, name, scope, source, daily_since=daily_since)
            submitted.append({"id": job_id, "created": created, "reuse_reason": reuse_reason, "provider": name})
        if not submitted:
            if daily_since:
                return {"id": None, "created": False, "reuse_reason": next(iter(skipped.values()))}
            raise HTTPException(409, skipped)
        app.state.wake.set()
        primary = {k: v for k, v in submitted[0].items() if k != "provider"}
        if len(submitted) == 1 and not skipped:
            return primary
        return {**primary, "jobs": submitted, "skipped": skipped}

    def evaluation_config():
        config = app.state.config
        if not config.evaluation:
            raise HTTPException(404, "No evaluation configured")
        return config.evaluation, config.default_schedule, ZoneInfo(config.default_schedule.timezone)

    @app.get("/evaluation")
    def evaluation():
        trial, schedule, zone = evaluation_config()
        today = utcnow().astimezone(zone).date()
        with store.connect() as db:
            history = [dict(r) for r in db.execute(
                "SELECT id,profile,provider,state,json_extract(snapshot,'$.evaluation.day') AS day "
                "FROM jobs WHERE day BETWEEN ? AND ? ORDER BY created_at", (str(trial.start), str(trial.end)))]
        return {"configuration": trial, "end": trial.end, "today": today, "schedule": schedule,
                "status": "armed" if today < trial.start else "complete" if today > trial.end else "active",
                "live_provider": provider.identifier, "jobs": history}

    @app.post("/monitor", status_code=202)
    async def monitor(request: MonitorRequest):
        trial, schedule, zone = evaluation_config()
        now = utcnow().astimezone(zone)
        scheduled = request.source == "schedule"
        if request.scenario is not None and not demo:
            raise HTTPException(422, "Scenarios require the isolated demo")
        scenario = demo.select(request.scenario) if demo else None
        if scheduled and now.time() < schedule.daily_time:
            return {"follow": False, "recover": False, "reason": "not_due", "status": "skipped"}
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        snapshots = {name: job_snapshot(find_profile(name)[1]) for name in trial.profiles}
        if demo:
            for snapshot in snapshots.values():
                snapshot["simulation"] = scenario
            # Separate scenarios get independent runs; exact repeats use the batch outbox.
            midnight = now
        active = scheduled and trial.start <= now.date() <= trial.end
        scope_id = digest([str(now.date()), request.source, provider.identifier, snapshots, active])
        previous = {}
        if scheduled:
            with store.connect() as db:
                batch = batches.latest(db, scope_id)
                if batch:
                    if demo or not json.loads(batch["skipped"]):
                        app.state.wake.set()
                        return batches.catch_up(db, batch)
                    previous = {(j["profile"], j["provider"]): j for j in json.loads(batch["jobs"])}
        submitted, skipped = [], []
        for name, adapter, scope in daily_scopes(trial, snapshots, now.date(), zone, provider.identifier, scheduled):
            if (name, adapter) in previous:
                submitted.append({**previous[name, adapter], "created": False, "reuse_reason": "existing_batch"})
                continue
            if scope["as_of"] > scope["profile"]["date_through"]:
                skipped.append(f"{name}/{adapter}: expired")
                continue
            if adapter != provider.identifier:
                entry = app.state.registry.entries.get(adapter)
                if not entry or Capability.CACHED not in entry.capabilities or Capability.LIVE in entry.capabilities:
                    skipped.append(f"{name}/{adapter}: expected a cache-only provider")
                    continue
            elif "evaluation" in scope and "shares" not in scope["evaluation"]:
                skipped.append(f"{name}/{adapter}: discovery must use a separate provider")
                continue
            result = enqueue(name, scope, request.source, daily_since=midnight if scheduled else None)
            if result["id"]:
                submitted.append({"profile": name, "provider": adapter, **result})
            else:
                skipped.append(f"{name}/{adapter}: {result['reuse_reason']}")
        result = batches.remember(store, scope_id, now.date(), request.source, active, submitted, skipped)
        if result["follow"]:
            app.state.changed.set()
        return result

    def find_batch(db, batch_id):
        batch = db.execute("SELECT * FROM monitor_batches WHERE id=?", (batch_id,)).fetchone()
        if not batch:
            raise HTTPException(404, "Unknown report")
        return batch

    @app.get("/batches/{batch_id}")
    def batch_report(batch_id: str):
        with store.connect() as db:
            db.execute("BEGIN")
            return batches.report(db, find_batch(db, batch_id))

    @app.post("/batches/{batch_id}/claim")
    def claim_report(batch_id: str):
        with store.connect(write=True) as db:
            batch = find_batch(db, batch_id)
            result = batches.claim(db, batch)
            if not result["claimed"]:
                return result
            settings = delivery_settings()
            if demo:
                demo.configure_delivery(batches.members(db, batch), settings)
            return {**result, **settings}

    @app.get("/monitor-delivery")
    def delivery_settings():
        trial, _, _ = evaluation_config()
        settings = find_profile(trial.profiles[0])[1].notifications
        return settings.model_dump(include={"channel", "email_from", "email_to"})

    @app.post("/batches/{batch_id}/outcome")
    def delivery_outcome(batch_id: str, receipt: Receipt):
        with store.connect(write=True) as db:
            if not batches.acknowledge(db, batch_id, receipt.claim, receipt.status):
                raise HTTPException(409, "Unknown claim or conflicting delivery outcome")
        return {"status": receipt.status}

    @app.get("/outbox")
    def outbox():
        with store.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT id,day,source,status,updated_at FROM monitor_batches WHERE status!='delivered' ORDER BY rowid"
            )]

    @app.post("/batches/{batch_id}/resolve")
    def resolve_delivery(batch_id: str, resolution: Resolution):
        """Operator action after checking SMTP receipts; never infer non-delivery from a timeout."""
        with store.connect(write=True) as db:
            if not db.execute("UPDATE monitor_batches SET status=?,claim=NULL,updated_at=? "
                              "WHERE id=? AND status IN ('failed','claimed')",
                              (resolution.status, utcnow().isoformat(), batch_id)).rowcount:
                raise HTTPException(409, "No uncertain or failed claim to resolve")
        return {"status": resolution.status}

    @app.get("/monitor/{job_ids}")
    def monitor_report(job_ids: str):
        trial, _, _ = evaluation_config()
        ids = job_ids.split(",")
        if len(set(ids)) != len(ids) or len(ids) > 2 * len(trial.profiles):
            raise HTTPException(422, "Expected distinct monitor job IDs")
        jobs = [find_job(identifier) for identifier in ids]
        if any(j["profile"] not in trial.profiles for j in jobs):
            raise HTTPException(422, "Job outside monitor profiles")
        return consolidated(store, jobs)

    @app.get("/evaluation/results")
    def evaluation_results():
        trial, _, _ = evaluation_config()
        with store.connect() as db:
            db.execute("BEGIN")
            return batches.evaluation_reports(db, trial)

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
                currency=profile.currency, language=profile.language, children=profile.children, infants=profile.infants,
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
                "SELECT id,profile,provider,source,state,reason,created_at,finished_at FROM jobs ORDER BY created_at DESC LIMIT ?",
                (limit,),
            )]

    @app.get("/jobs/{job_id}")
    def status(job_id: str):
        job = find_job(job_id)
        return {**{key: job[key] for key in ("id", "provider", "state", "reason", "started_at", "finished_at")},
                "retry_at": json.loads(job["snapshot"]).get("connection", {}).get("retry_at")}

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
            total = planned_count(job)
            planned = plan(profile, origins, destinations, today, json.loads(job["snapshot"]).get("variants"))
        else:
            total, planned = len(targeted), iter(targeted)
        progress = store.progress(job["profile"], job["provider"])
        with store.connect() as conn:
            attempts = {}
            for attempt in conn.execute(
                "SELECT a.id,a.query,a.kind,a.started_at,a.finished_at,a.state,a.request_sent,a.error,u.page,"
                "a.raw_gzip IS NOT NULL AS raw_available FROM attempts a JOIN request_usage u ON u.attempt=a.id "
                "WHERE a.job=? ORDER BY a.id", (job_id,),
            ):
                attempts.setdefault(attempt["query"], []).append(dict(attempt))
            decisions = {}
            for d in conn.execute("SELECT * FROM decisions WHERE job=?", (job_id,)):
                arm = {0: "active", 1: "shadow"}.get(d["shadow"], f"shadow_{d['shadow']}")
                decisions.setdefault(d["query"], {})[arm] = {
                    "position": d["position"], "score": d["score"], **json.loads(d["reason"]),
                }
        items = []
        for query in islice(planned, offset, offset + limit):
            key = query.key(job["provider"], job["profile"])
            history = progress.get(query)
            tried = attempts.get(key, [])
            states = [attempt["state"] for attempt in tried if attempt["kind"] == "discovery"]
            state = states[-1] if states else "deferred"
            if state == "empty" and "results" in states:
                state = "results"
            items.append({
                "id": key, "query": query, "last_attempt": history.last_attempt if history else None,
                "last_success": history.last_success if history else None,
                "state": state,
                "attempts": tried,
                "decisions": decisions.get(key, {"why": "outside recorded shortlist or not planned"}),
            })
        return {"total": total, "offset": offset, "items": items}

    @app.get("/jobs/{job_id}/decisions")
    def decisions(job_id: str, shadow: bool = False, budget: Annotated[int | None, Param(ge=2)] = None,
                  offset: Annotated[int, Param(ge=0)] = 0,
                  limit: Annotated[int, Param(ge=1, le=1000)] = 200):
        find_job(job_id)
        with store.connect() as conn:
            rows = conn.execute("""
                SELECT d.*,a.job AS observed_job,a.state AS observed_state,a.finished_at AS observed_at,
                    (SELECT min(o.base_minor) FROM observations o JOIN observation_sources s ON s.observation=o.id
                     WHERE o.attempt=a.id AND o.currency=json_extract(d.data,'$.currency')
                     AND s.event NOT IN ('expired','repeat') AND a.state='results') AS observed_min_minor
                FROM decisions d LEFT JOIN attempts a ON a.id=(
                    SELECT x.id FROM attempts x WHERE x.query=d.query AND x.started_at>=d.decided_at
                       AND x.kind='discovery' AND x.finished_at IS NOT NULL ORDER BY x.started_at,x.id LIMIT 1
                )
                WHERE d.job=? AND (d.shadow>0)=? AND (? IS NULL OR d.shadow=?)
                ORDER BY d.position IS NULL,d.shadow,d.position,d.query LIMIT ? OFFSET ?
            """, (job_id, shadow or budget is not None, budget, budget, limit, offset))
            return [{**dict(row), "data": json.loads(row["data"]), "reason": json.loads(row["reason"]),
                     "observed_in_run": row["observed_job"] == job_id} for row in rows]

    @app.get("/jobs/{job_id}/observations")
    def observations(job_id: str, offset: Annotated[int, Param(ge=0)] = 0):
        find_job(job_id)
        with store.connect() as conn:
            rows = conn.execute(
                "SELECT o.*, s.*, a.query, a.kind, a.state, v.outcome AS recheck, v.checked_at "
                "FROM observations o JOIN attempts a ON a.id=o.attempt "
                "JOIN observation_sources s ON s.observation=o.id "
                "LEFT JOIN verifications v ON v.discovery=o.id WHERE a.job=? ORDER BY o.id LIMIT 100 OFFSET ?",
                (job_id, offset),
            ).fetchall()
            return [{**dict(row), "data": json.loads(row["data"])} for row in rows]

    @app.get("/itineraries/{itinerary}/history")
    def history(itinerary: str, offset: Annotated[int, Param(ge=0)] = 0):
        with store.connect() as conn:
            rows = conn.execute(
                "SELECT o.*, s.*, a.job, a.query, a.kind, a.state, q.data AS search_query, v.checked_at "
                "FROM observations o JOIN attempts a ON a.id=o.attempt JOIN queries q ON q.id=a.query "
                "JOIN observation_sources s ON s.observation=o.id "
                "LEFT JOIN verifications v ON v.discovery=o.id "
                "WHERE o.itinerary=? ORDER BY o.retrieved_at DESC, o.id DESC LIMIT 100 OFFSET ?", (itinerary, offset),
            ).fetchall()
            return [{**dict(row), "data": json.loads(row["data"]), "search_query": Query.model_validate_json(row["search_query"])}
                    for row in rows]

    @app.get("/flights/{physical_key}/offers")
    def comparison(physical_key: str, offset: Annotated[int, Param(ge=0)] = 0):
        with store.connect() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT o.id,o.itinerary,o.base_minor,o.currency,o.total_minor,o.total_currency,o.retrieved_at,"
                "o.verification_status,s.fare_key,s.event,s.provider,s.market,s.mode,s.expires_at "
                "FROM observation_sources s JOIN observations o ON s.observation=o.id WHERE s.physical_key=? "
                "ORDER BY o.retrieved_at DESC LIMIT 100 OFFSET ?", (physical_key, offset),
            )]

    @app.get("/itineraries/{itinerary}/enrichments")
    def enrichments(itinerary: str):
        with store.connect() as conn:
            return [{**dict(row), "data": json.loads(row["data"])} for row in conn.execute(
                "SELECT * FROM enrichments WHERE itinerary=? ORDER BY id DESC LIMIT 100", (itinerary,)
            )]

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
    analytics_path=Path(os.environ["FLYAWAY_ANALYTICS"]) if os.getenv("FLYAWAY_ANALYTICS") else None,
)
