import asyncio
import json
import logging
import random
import sqlite3
import time
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .models import Offer, Outcome, Provider, Query, SearchResponse
from .planning import compare_leads, schedule
from .providers import Capability, Permission, Registration, Registry, existing
from .requests import Deferred
from .report import coverage, job_scope, job_targets, results
from .search import assess, matches
from .store import Store, stamp, utcnow

logger = logging.getLogger("flyaway")


def event(name: str, **fields: object) -> None:
    logger.info(json.dumps({"event": name, **fields}))


@dataclass(frozen=True)
class Attempt:
    id: int
    result: SearchResponse
    observations: list[int]


class ConnectionDelay(Exception):
    def __init__(self, reason, seconds):
        super().__init__(reason)
        self.seconds = seconds


async def check_connection(store, entry, settings):
    result = await entry.adapter.check_connectivity()
    if result.status == "blocked":
        seconds = max(settings.restriction_pause_seconds, result.retry_after)
        with store.connect(write=True) as db:
            store.record_pause(db, entry.identifier, utcnow() + timedelta(seconds=seconds), result.reason)
    elif result.status == "offline":
        raise ConnectionDelay(result.reason, max(settings.connectivity_retry_minutes * 60, result.retry_after))


class Execution:
    def __init__(self, store: Store, job: sqlite3.Row, provider: Provider | Registration, keep_raw: bool):
        self.store = store
        self.job = job
        started = time.monotonic()
        self.profile, origins, destinations, today = job_scope(job)
        self.settings = self.profile.search
        snapshot = json.loads(job["snapshot"])
        self.connection = snapshot.get("connection", {})
        self.deadline = started + self.settings.max_seconds - self.connection.get("used_seconds", 0)
        self.timezone = ZoneInfo(self.profile.departure_timezone)
        self.entry = provider if isinstance(provider, Registration) else existing(provider)
        self.provider = self.entry.adapter
        self.limits = self.entry.limits
        self.keep_raw = keep_raw and self.entry.policy.raw == Permission.ALLOWED
        self.cooldown = store.pause(self.entry.identifier)
        self.deferred = None
        targets = job_targets(job)
        variants = self.entry.validate(self.profile, job["source"] == "schedule")
        if variants != snapshot.get("variants", [{}]):
            raise ValueError("Provider search scope changed while queued")
        self.has_dates = bool(targets) if targets is not None else today <= self.profile.date_through
        self.queries = []
        self.leads = {}
        if self.has_dates and self.cooldown is None:
            self.queries, self.leads, self.deferred = schedule(
                store, job, self.entry, self.profile, origins, destinations, today, targets, variants,
            )
        self.lock = asyncio.Lock()
        self.next_request_at = 0.0
        last_request = store.last_request(self.entry.identifier)
        if last_request:
            last_started, last_spacing = last_request
            rest = max(last_spacing, self.settings.min_interval_seconds) - (utcnow() - last_started).total_seconds()
            self.next_request_at = time.monotonic() + max(0, rest)
        self.request_slots = 0
        self.rechecks = 0
        if self.connection:
            with store.connect() as db:
                self.request_slots, self.rechecks = db.execute(
                    "SELECT count(*),count(*) FILTER (WHERE kind='verification') FROM attempts WHERE job=?",
                    (job["id"],),
                ).fetchone()

    def can_start(self) -> bool:
        return (
            self.cooldown is None and self.request_slots < self.settings.max_requests
            and max(time.monotonic(), self.next_request_at) < self.deadline
        )

    async def attempt(self, query: Query, kind: str) -> Attempt | None:
        async with self.lock:
            if not self.can_start():
                return None
            await asyncio.sleep(max(0, self.next_request_at - time.monotonic()))
            if not self.can_start() or query.day < datetime.now(self.timezone).date():
                return None
            while True:
                try:
                    attempt_id = self.store.begin_attempt(self.job, query, kind, self.limits)
                    break
                except Deferred as exc:
                    if not exc.delay or time.monotonic() + exc.delay >= self.deadline:
                        self.deferred = str(exc)
                        return None
                    await asyncio.sleep(exc.delay)
                    if not self.can_start():
                        return None
            timeout = min(self.limits.timeout_seconds, self.settings.timeout_seconds, self.deadline - time.monotonic())
            self.request_slots += 1
            self.next_request_at = time.monotonic() + self.settings.min_interval_seconds
        try:
            async with asyncio.timeout(timeout):
                response = await self.provider.search(query, timeout)
        except Exception as exc:
            response = SearchResponse([], Outcome.FAILED, error=f"Provider failure ({type(exc).__name__})",
                                      request_sent=None, retryable=isinstance(exc, (TimeoutError, OSError)))
        if Capability.CACHED in self.entry.capabilities and Capability.LIVE not in self.entry.capabilities:
            response = replace(response, offers=[o.model_copy(update={"indicative": True}) for o in response.offers])
        pause = response.retry_after or None
        if response.outcome == Outcome.BLOCKED:
            pause = max(self.settings.restriction_pause_seconds if self.entry.legacy else self.limits.cooldown_seconds,
                        response.retry_after or 0)
        observations = self.store.finish_attempt(
            self.job, query, attempt_id, kind, response, keep_raw=self.keep_raw, pause_seconds=pause, limits=self.limits,
        )
        self.cooldown = self.store.pause(self.provider.identifier)
        event(
            "provider_attempt", job=self.job["id"], attempt=attempt_id, kind=kind,
            origin=query.origin, destination=query.destination, day=str(query.day),
            outcome=response.outcome, rows=len(response.offers), error=response.error,
        )
        return Attempt(attempt_id, response, observations)

    async def discover(self, query: Query) -> Attempt | None:
        last = None
        for retry in range(min(self.settings.retry_limit, self.limits.retries) + 1):
            if retry:
                delay = max(self.settings.backoff_seconds, self.limits.backoff_seconds) * 2 ** (retry - 1)
                jitter = random.uniform(0, self.limits.jitter_seconds)
                if not self.can_start() or time.monotonic() + delay + jitter >= self.deadline:
                    break
                await asyncio.sleep(delay)
                await asyncio.sleep(jitter)
            current = await self.attempt(query, "discovery")
            if current is None:
                break
            last = current
            if not current.result.retryable or current.result.outcome == Outcome.BLOCKED:
                break
        if last and last.result.next_page and last.result.next_page > query.page and self.can_start():
            return await self.discover(query.model_copy(update={"page": last.result.next_page})) or last
        return last

    async def recheck(self, query: Query, discovery: Attempt) -> None:
        if Capability.LIVE not in self.entry.capabilities or discovery.result.outcome != Outcome.RESULTS:
            return
        candidates: list[tuple[int, Offer]] = []
        for observation, offer in zip(discovery.observations, discovery.result.offers, strict=True):
            assessment = assess(offer, self.profile)
            if (
                offer.identity(self.provider.identifier) and offer.base_price and not offer.indicative
                and (assessment.promising or not (assessment.failed or assessment.unknown))
            ):
                candidates.append((observation, offer))
        if not candidates or self.rechecks >= self.settings.max_rechecks:
            return
        # A repeat of the exact route/date can check all candidates from this quote.
        check = await self.attempt(query, "verification")
        if check is None:
            return
        self.rechecks += 1
        for observation, initial in candidates:
            if check.result.outcome not in {Outcome.RESULTS, Outcome.EMPTY}:
                outcome, detail = "request_error", check.result.error or str(check.result.outcome)
            elif any(matches(initial, offer, self.provider.identifier) for offer in check.result.offers):
                outcome, detail = "matched", "Same itinerary, displayed fare, duration and reported baggage fields"
            else:
                outcome, detail = "not_reproduced", "Same itinerary and quote could not be reproduced"
            self.store.verification(observation, check.id, stamp(), outcome, detail)

    async def run(self) -> tuple[str, str]:
        if not self.has_dates:
            return "expired", "No unexpired departure dates"
        size = min(self.settings.max_concurrent, self.limits.max_concurrent)
        failures = 0
        failure_limit = self.settings.max_consecutive_failures
        stopped_for_failures = False
        for offset in range(0, len(self.queries), size):
            if stopped_for_failures or not self.can_start():
                break
            batch = self.queries[offset:offset + size]
            outcomes = await asyncio.gather(*(self.discover(query) for query in batch), return_exceptions=True)
            transport_failure = False
            for query, discovery in zip(batch, outcomes, strict=True):
                if isinstance(discovery, BaseException):
                    raise discovery
                if discovery is None:
                    continue
                if query in self.leads:
                    compare_leads(self.store, self.leads[query], discovery)
                if discovery.result.outcome in {Outcome.FAILED, Outcome.INVALID}:
                    transport_failure |= discovery.result.outcome == Outcome.FAILED and not discovery.result.request_sent
                    failures += 1
                    if failure_limit and failures >= failure_limit and not self.connection:
                        stopped_for_failures = True
                        break
                else:
                    failures = 0
                if self.can_start():
                    await self.recheck(query, discovery)
            # A run of bad route-specific payloads is not evidence that the
            # remaining airports have no fares. Check the connection instead.
            if (self.connection and self.can_start() and offset + size < len(self.queries)
                    and (transport_failure or (failure_limit and failures >= failure_limit))):
                await check_connection(self.store, self.entry, self.settings)
                self.cooldown = self.store.pause(self.entry.identifier)
                failures = 0
        counts, _ = coverage(self.store, self.job)
        if self.cooldown is not None:
            return "blocked", f"{self.cooldown['reason']}; provider paused until {self.cooldown['until_at']}"
        if stopped_for_failures:
            return "partial", f"Stopped after {failure_limit} consecutive failed searches"
        if counts["successful"] == counts["planned"]:
            return "completed", "Every planned combination was queried successfully"
        if self.deferred:
            return "partial", self.deferred
        if counts["deferred"]:
            if self.request_slots >= self.settings.max_requests:
                reason = "Request budget reached"
            elif max(time.monotonic(), self.next_request_at) >= self.deadline:
                reason = "Execution time budget reached"
            else:
                reason = "Remaining combinations postponed by refresh, priority or eligibility rules"
        else:
            reason = "One or more combinations did not return valid results"
        return "partial", reason


async def run_job(store, job, entry, keep_raw):
    snapshot = json.loads(job["snapshot"])
    departure_zone = ZoneInfo(snapshot["profile"].get("departure_timezone", snapshot["timezone"]))
    now = utcnow()
    trial_day = snapshot.get("evaluation", {}).get("day")
    if trial_day and str(now.astimezone(ZoneInfo(snapshot["timezone"])).date()) != trial_day:
        return "partial", "Local evaluation day ended before the batch could finish"
    snapshot["as_of"] = now.astimezone(departure_zone).date().isoformat()
    connection = snapshot.get("connection")
    if connection:
        connection.pop("retry_at", None)
    store.update_snapshot(job["id"], snapshot)
    job = store.job(job["id"])
    started = None
    try:
        if connection:
            if now >= datetime.fromisoformat(connection["until"]):
                return "partial", "Local search day ended while awaiting connectivity"
            profile, _, _, today = job_scope(job)
            if today <= profile.date_through and not store.pause(entry.identifier):
                entry.validate(profile, job["source"] == "schedule")
                await check_connection(store, entry, profile.search)
        started = time.monotonic()
        execution = await asyncio.to_thread(Execution, store, job, entry, keep_raw)
        return await execution.run()
    except ConnectionDelay as delay:
        elapsed = time.monotonic() - started if started is not None else 0
        retry = store.defer_connection(job, delay.seconds, str(delay), elapsed)
        event("connection_deferred", job=job["id"], retry_at=retry, reason=str(delay))
        return None


async def worker(store: Store, registry: Registry, wake: asyncio.Event, keep_raw: bool,
                 changed: asyncio.Event | None = None) -> None:
    while True:
        wake.clear()
        job = store.next_job()
        if job is None:
            with suppress(TimeoutError):
                await asyncio.wait_for(wake.wait(), timeout=store.retry_delay())
            continue
        if changed:
            changed.set()
        try:
            result = await run_job(store, job, registry.entries[job["provider"]], keep_raw)
            if result is None:
                if changed:
                    changed.set()
                continue
            state, reason = result
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(json.dumps({"event": "job_failed", "job": job["id"]}))
            state, reason = "failed", "Unexpected service failure; see service logs"
        store.finish_job(job["id"], state, reason)
        event("job_finished", job=job["id"], state=state, reason=reason)
        try:
            results(store, store.job(job["id"]))
        except Exception:
            logger.exception(json.dumps({"event": "report_failed", "job": job["id"]}))
        if changed:
            changed.set()
