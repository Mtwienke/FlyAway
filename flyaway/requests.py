"""Provider-wide reservations. All admission reads and the attempt insert share BEGIN IMMEDIATE."""

from datetime import datetime, timedelta

from .config import Limits
from .models import Query


class Deferred(Exception):
    def __init__(self, reason: str, delay: float | None = None):
        super().__init__(reason)
        self.delay = delay


def usage(db, provider, now, limits: Limits):
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    month = today.replace(day=1)
    result = {}
    for period, since, quota, spend in (
        ("day", today, limits.per_day, limits.daily_micros),
        ("month", month, limits.per_month, limits.monthly_micros),
    ):
        count, cost = db.execute(
            "SELECT count(*),coalesce(sum(cost_micros),0) FROM request_usage u "
            "JOIN attempts a ON a.id=u.attempt WHERE u.provider=? AND u.started_at>=? "
            "AND a.request_sent IS NOT 0", (provider, since.isoformat()),
        ).fetchone()
        result[period] = {
            "requests": count, "remaining": max(quota - count, 0) if quota is not None else None,
            "estimated_micros": cost, "remaining_micros": max(0, spend - cost),
        }
    return result


def admit(db, job, query: Query, kind, now, limits: Limits):
    provider = job["provider"]
    fingerprint = query.key(provider, "")
    if db.execute("SELECT 1 FROM provider_pause WHERE provider=? AND until_at>?",
                  (provider, now.isoformat())).fetchone():
        raise Deferred("Provider cooldown")
    active = db.execute(
        "SELECT u.fingerprint FROM attempts a JOIN request_usage u ON u.attempt=a.id "
        "WHERE u.provider=? AND a.state='in_flight'", (provider,),
    ).fetchall()
    if any(row[0] == fingerprint for row in active):
        raise Deferred("Identical request in flight")
    if len(active) >= limits.max_concurrent:
        raise Deferred("Provider concurrency limit", 0.1)
    previous = db.execute(
        "SELECT u.started_at,a.finished_at,a.state,a.job,j.source FROM request_usage u JOIN attempts a ON a.id=u.attempt "
        "JOIN jobs j ON j.id=a.job "
        "WHERE u.provider=? AND u.fingerprint=? AND u.page=? AND a.request_sent IS NOT 0 "
        "ORDER BY u.started_at DESC LIMIT 1", (provider, fingerprint, query.page),
    ).fetchone()
    if previous:
        started, finished, state, previous_job, source = previous
        if (job["source"] == source == "schedule" and previous_job != job["id"]
                and (finished or started) >= job["created_at"]):
            raise Deferred("Already requested by overlapping job")
        if previous_job != job["id"] or state in {"results", "empty"}:
            if (now - datetime.fromisoformat(started)).total_seconds() < limits.min_refresh_seconds:
                raise Deferred("Minimum refresh interval")
            if state in {"results", "empty"} and (now - datetime.fromisoformat(finished)).total_seconds() < limits.ttl_seconds:
                raise Deferred("Cached response still within TTL")
    for period, values in usage(db, provider, now, limits).items():
        if values["remaining"] == 0:
            raise Deferred(f"Provider {period} request limit")
        if values["remaining_micros"] < limits.cost_micros:
            raise Deferred(f"Provider {period} spending limit")
    for seconds, cap in ((1, limits.per_second), (60, limits.per_minute)):
        if not cap:
            continue
        oldest = db.execute(
            "SELECT u.started_at FROM request_usage u JOIN attempts a ON a.id=u.attempt "
            "WHERE u.provider=? AND u.started_at>? AND a.request_sent IS NOT 0 "
            "ORDER BY u.started_at DESC LIMIT 1 OFFSET ?",
            (provider, (now - timedelta(seconds=seconds)).isoformat(), cap - 1),
        ).fetchone()
        if oldest:
            delay = seconds - (now - datetime.fromisoformat(oldest[0])).total_seconds()
            raise Deferred("Rolling request rate limit", max(0.01, delay))
    return fingerprint
