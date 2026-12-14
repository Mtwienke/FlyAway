import gzip
import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Iterator
from uuid import uuid4

from .config import Airport, Configuration, Limits, Profile, Retention
from .matching import record_source
from .migrate import initialize
from .models import Offer, Query, SearchResponse, digest
from .requests import admit
from .search import Progress, assess


def utcnow() -> datetime:
    return datetime.now(UTC)


def stamp() -> str:
    return utcnow().isoformat()


def same_search_scope(previous: dict, current: dict) -> bool:
    if "targets" in previous or "retry_of" in previous:
        return False
    earlier, later = previous["profile"], current["profile"]
    query_fields = ("date_from", "date_through", "trip", "adults", "cabin", "currency", "language")
    return (
        previous["origins"] == current["origins"] and previous["destinations"] == current["destinations"]
        and all(earlier[key] == later[key] for key in query_fields)
        and all(earlier.get(key) == later.get(key) for key in ("return_from", "return_through"))
        and all(earlier.get(key, 0) == later.get(key, 0) for key in ("children", "infants"))
        and previous.get("variants", [{}]) == current.get("variants", [{}])
        and earlier["search"]["max_requests"] >= later["search"]["max_requests"]
    )


class Store:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def initialize(self, config: Configuration, airports: dict[str, Airport]) -> None:
        initialize(self.path)
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executemany(
                "INSERT INTO airports VALUES (?,?) ON CONFLICT(code) DO UPDATE SET data=excluded.data",
                [(code, airport.model_dump_json()) for code, airport in airports.items()],
            )
            conn.executemany(
                "INSERT INTO profiles VALUES (?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                [(name, profile.model_dump_json()) for name, profile in config.profiles.items()],
            )

    def recover(self) -> None:
        now = stamp()
        with self.connect(write=True) as conn:
            conn.execute(
                "UPDATE attempts SET state='interrupted', finished_at=?, error='Service restarted during attempt' "
                "WHERE state='in_flight'", (now,),
            )
            conn.execute(
                "UPDATE jobs SET state='queued', reason='Resuming after restart' "
                "WHERE state='running' AND json_type(snapshot,'$.connection')='object'",
            )
            conn.execute(
                "UPDATE jobs SET state='interrupted', finished_at=?, reason='Service restarted during job' "
                "WHERE state='running'", (now,),
            )

    def prune(self, retention: Retention) -> None:
        now = utcnow()
        raw_cutoff = (now - timedelta(days=retention.raw_days)).isoformat()
        history_cutoff = (now - timedelta(days=retention.history_days)).isoformat()
        with self.connect(write=True) as conn:
            conn.execute("UPDATE attempts SET raw_gzip=NULL WHERE started_at<? AND raw_gzip IS NOT NULL", (raw_cutoff,))
            conn.execute("DELETE FROM notifications WHERE created_at<?", (history_cutoff,))
            conn.execute("DELETE FROM monitor_batches WHERE updated_at<? AND status='delivered'", (history_cutoff,))
            # Deleting jobs cascades through attempts to original observations.
            conn.execute("DELETE FROM jobs WHERE finished_at<? AND NOT EXISTS "
                         "(SELECT 1 FROM attempts WHERE job=jobs.id) AND NOT EXISTS "
                         "(SELECT 1 FROM monitor_batches b,json_each(b.jobs) j "
                         "WHERE json_extract(j.value,'$.id')=jobs.id)", (history_cutoff,))
            conn.execute("UPDATE queries SET last_price=NULL WHERE last_success<? AND last_price IS NOT NULL", (history_cutoff,))

    def start_job(
        self, profile: str, provider: str, snapshot: dict, source: str, *, daily_since: datetime | None = None,
    ) -> tuple[str, bool, str | None]:
        now = utcnow()
        settings = snapshot["profile"]["search"]
        with self.connect(write=True) as conn:
            # Daily runs must match both the local day and the full search scope
            # below, even when a smaller or overnight job is still queued.
            if daily_since is None and not settings["allow_overlap"]:
                active = conn.execute(
                    "SELECT id FROM jobs WHERE profile=? AND provider=? AND state IN ('queued','running') "
                    "ORDER BY created_at LIMIT 1", (profile, provider),
                ).fetchone()
                if active:
                    return active["id"], False, "existing_job"
            if daily_since is not None:
                recent = conn.execute(
                    """SELECT j.id, j.snapshot FROM jobs j
                       WHERE j.profile=? AND j.provider=? AND j.created_at>=?
                         AND (j.state IN ('queued','running','completed')
                              OR (j.state='partial' AND json_type(j.snapshot,'$.evaluation')='object') OR EXISTS (
                             SELECT 1 FROM attempts a WHERE a.job=j.id
                               AND a.kind='discovery' AND a.request_sent IS NOT 0
                         ))
                       ORDER BY j.created_at DESC""",
                    (profile, provider, daily_since.astimezone(UTC).isoformat()),
                )
                for previous in recent:
                    if same_search_scope(json.loads(previous["snapshot"]), snapshot):
                        return previous["id"], False, "already_ran_today"
            elif source == "schedule":
                cutoff = now - timedelta(hours=settings["minimum_scheduled_interval_hours"])
                recent = conn.execute(
                    "SELECT id FROM jobs WHERE profile=? AND provider=? AND source='schedule' AND created_at>=? "
                    "ORDER BY created_at DESC LIMIT 1", (profile, provider, cutoff.isoformat()),
                ).fetchone()
                if recent:
                    return recent["id"], False, "schedule_interval"
            job_id = uuid4().hex
            conn.execute(
                "INSERT INTO jobs(id,profile,provider,state,source,snapshot,created_at) VALUES (?,?,?,'queued',?,?,?)",
                (job_id, profile, provider, source, json.dumps(snapshot), now.isoformat()),
            )
        return job_id, True, None

    def next_job(self) -> sqlite3.Row | None:
        with self.connect(write=True) as conn:
            now = stamp()
            job = conn.execute(
                "SELECT id FROM jobs WHERE state='queued' AND coalesce(json_extract(snapshot,'$.connection.retry_at'),'')<=? "
                "ORDER BY created_at LIMIT 1", (now,),
            ).fetchone()
            if not job:
                return None
            return conn.execute(
                "UPDATE jobs SET state='running',started_at=coalesce(started_at,?),reason=NULL WHERE id=? RETURNING *",
                (now, job["id"]),
            ).fetchone()

    def retry_delay(self) -> float | None:
        with self.connect() as conn:
            retry_at = conn.execute(
                "SELECT min(json_extract(snapshot,'$.connection.retry_at')) FROM jobs WHERE state='queued'"
            ).fetchone()[0]
        if retry_at:
            return max(0, (datetime.fromisoformat(retry_at) - utcnow()).total_seconds())
        return None

    def defer_connection(self, job, seconds, reason, elapsed):
        """One unreachable transport delays its pending profiles together, not other providers."""
        retry = (utcnow() + timedelta(seconds=seconds)).isoformat()
        with self.connect(write=True) as conn:
            rows = conn.execute(
                "SELECT id,snapshot FROM jobs WHERE provider=? AND (id=? OR state='queued') "
                "AND json_type(snapshot,'$.connection')='object'", (job["provider"], job["id"]),
            ).fetchall()
            for row in rows:
                scope = json.loads(row["snapshot"])
                check = scope["connection"]
                check["retry_at"] = min(check["until"], max(retry, check.get("retry_at", "")))
                check["deferrals"] = check.get("deferrals", 0) + 1
                if row["id"] == job["id"]:
                    check["used_seconds"] = check.get("used_seconds", 0) + elapsed
                conn.execute("UPDATE jobs SET state='queued',snapshot=?,reason=? WHERE id=?",
                             (json.dumps(scope), reason, row["id"]))
        return retry

    def job(self, job_id: str) -> sqlite3.Row | None:
        with self.connect() as conn:
            return conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()

    def update_snapshot(self, job_id: str, snapshot: dict) -> None:
        with self.connect(write=True) as conn:
            conn.execute("UPDATE jobs SET snapshot=? WHERE id=?", (json.dumps(snapshot), job_id))

    def finish_job(self, job_id: str, state: str, reason: str) -> None:
        with self.connect(write=True) as conn:
            now = stamp()
            conn.execute(
                "UPDATE attempts SET state='interrupted', finished_at=?, error=? WHERE job=? AND state='in_flight'",
                (now, reason, job_id),
            )
            conn.execute("UPDATE jobs SET state=?, finished_at=?, reason=? WHERE id=?", (state, now, reason, job_id))

    def progress(self, profile: str, provider: str) -> dict[Query, Progress]:
        with self.connect() as conn:
            return {
                Query.model_validate_json(row["data"]): Progress(row["last_attempt"], row["last_success"], row["last_price"])
                for row in conn.execute(
                    "SELECT * FROM queries WHERE profile=? AND provider=?", (profile, provider),
                )
            }

    def rotation_offset(self, job: sqlite3.Row) -> int:
        with self.connect() as conn:
            return conn.execute(
                "SELECT coalesce(sum(combination_count),0) FROM "
                "(SELECT count(DISTINCT a.query) AS combination_count FROM jobs j "
                "JOIN attempts a ON a.job=j.id WHERE j.profile=? AND j.provider=? AND j.id<>? "
                "AND a.kind='discovery' GROUP BY j.id)",
                (job["profile"], job["provider"], job["id"]),
            ).fetchone()[0]

    def pause(self, provider: str) -> sqlite3.Row | None:
        with self.connect() as conn:
            return conn.execute(
                "SELECT * FROM provider_pause WHERE provider=? AND until_at>?", (provider, stamp()),
            ).fetchone()

    @staticmethod
    def record_pause(conn, provider, until, reason):
        conn.execute(
            "INSERT INTO provider_pause VALUES (?,?,?) ON CONFLICT(provider) DO UPDATE SET "
            "until_at=excluded.until_at, reason=excluded.reason WHERE excluded.until_at>=provider_pause.until_at",
            (provider, until.isoformat(), reason),
        )

    def last_request(self, provider: str) -> tuple[datetime, float] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT a.started_at, json_extract(j.snapshot,'$.profile.search.min_interval_seconds') AS spacing "
                "FROM attempts a JOIN jobs j ON j.id=a.job WHERE j.provider=? "
                "AND a.request_sent IS NOT 0 ORDER BY a.id DESC LIMIT 1", (provider,),
            ).fetchone()
        if row:
            return datetime.fromisoformat(row["started_at"]), row["spacing"]
        return None

    def begin_attempt(self, job: sqlite3.Row, query: Query, kind: str, limits: Limits | None = None) -> int:
        limits = limits or Limits()
        query_id = query.key(job["provider"], job["profile"])
        with self.connect(write=True) as conn:
            instant = utcnow()
            now = instant.isoformat()
            fingerprint = admit(conn, job, query, kind, instant, limits)
            conn.execute(
                "INSERT INTO queries(id,profile,provider,data,last_attempt) VALUES (?,?,?,?,?) ON CONFLICT(id) "
                "DO UPDATE SET last_attempt=CASE WHEN ?='discovery' THEN excluded.last_attempt ELSE queries.last_attempt END",
                (query_id, job["profile"], job["provider"], query.model_dump_json(exclude={"page"}), now, kind),
            )
            attempt = conn.execute(
                "INSERT INTO attempts(job,query,kind,started_at,state) VALUES (?,?,?,?,'in_flight')",
                (job["id"], query_id, kind, now),
            ).lastrowid
            conn.execute("INSERT INTO request_usage VALUES (?,?,?,?,?,?,NULL,NULL)",
                         (attempt, job["provider"], fingerprint, now, query.page, limits.cost_micros))
            return attempt

    def finish_attempt(
        self, job: sqlite3.Row, query: Query, attempt: int, kind: str, result: SearchResponse,
        *, keep_raw: bool, pause_seconds: int | None, limits: Limits | None = None,
    ) -> list[int]:
        now = utcnow()
        raw = gzip.compress(result.raw) if keep_raw and result.raw is not None else None
        profile = Profile.model_validate(json.loads(job["snapshot"])["profile"])
        observations = []
        with self.connect(write=True) as conn:
            conn.execute(
                "UPDATE attempts SET finished_at=?, state=?, request_sent=?, error=?, raw_gzip=? WHERE id=?",
                (now.isoformat(), result.outcome, result.request_sent, result.error, raw, attempt),
            )
            conn.execute("UPDATE request_usage SET rate_remaining=?,rate_reset=? WHERE attempt=?",
                         (result.rate_remaining, result.rate_reset, attempt))
            if result.rate_remaining == 0:
                pause_seconds = max(pause_seconds or 0, result.rate_reset or 60)
            if limits and limits.circuit_failures and result.outcome in {"failed", "invalid"}:
                recent = conn.execute(
                    "SELECT a.state FROM request_usage u JOIN attempts a ON u.attempt=a.id "
                    "WHERE u.provider=? AND a.finished_at IS NOT NULL AND a.finished_at>=? "
                    "ORDER BY a.finished_at DESC LIMIT ?",
                    (job["provider"], (now - timedelta(seconds=limits.cooldown_seconds)).isoformat(),
                     limits.circuit_failures),
                ).fetchall()
                if len(recent) == limits.circuit_failures and all(r[0] in {"failed", "invalid"} for r in recent):
                    pause_seconds = max(pause_seconds or 0, limits.cooldown_seconds)
            if pause_seconds is not None:
                self.record_pause(conn, job["provider"], now + timedelta(seconds=pause_seconds),
                                  result.error or "Access restricted")
            if kind == "discovery" and result.outcome in {"results", "empty"}:
                last_price = min(
                    (o.base_price.minor for o in result.offers if (not o.expires_at or o.expires_at > now) and o.base_price
                     and o.base_price.currency == query.currency), default=None,
                )
                conn.execute(
                    "UPDATE queries SET last_success=?,last_price=CASE WHEN ?=1 OR last_price IS NULL THEN ? "
                    "ELSE min(last_price,coalesce(?,last_price)) END WHERE id=?",
                    (now.isoformat(), query.page, last_price, last_price, query.key(job["provider"], job["profile"])),
                )
            for index, offer in enumerate(result.offers):
                stable_id = offer.identity(job["provider"])
                itinerary = stable_id or digest([job["id"], attempt, index])
                data = offer.model_dump(mode="json")
                itinerary_data = {key: data[key] for key in (
                    "origin", "destination", "departure_day", "departure", "arrival", "duration_minutes",
                    "stops", "airlines", "segments", "layovers", "onward",
                )}
                conn.execute(
                    "INSERT OR IGNORE INTO itineraries VALUES (?,?,?,?,?)",
                    (itinerary, job["provider"], stable_id is not None, json.dumps(itinerary_data), now.isoformat()),
                )
                observation = conn.execute(
                    "INSERT INTO observations(itinerary,attempt,retrieved_at,provider_offer_id,base_minor,total_minor,"
                    "currency,total_currency,data,verification_status) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (itinerary, attempt, now.isoformat(), offer.provider_offer_id,
                     offer.base_price.minor if offer.base_price else None,
                     offer.total_price.minor if offer.total_price else None,
                     offer.base_price.currency if offer.base_price else None,
                     offer.total_price.currency if offer.total_price else None, offer.model_dump_json(),
                     assess(offer, profile, result_state=result.outcome).verification),
                ).lastrowid
                conn.execute("INSERT INTO baggage VALUES (?,?)", (observation, offer.baggage.model_dump_json()))
                record_source(conn, observation, job["provider"], query, offer, now)
                observations.append(observation)
        return observations

    def verification(
        self, discovery: int, attempt: int | None, checked_at: str | None, outcome: str, detail: str,
    ) -> None:
        with self.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO verifications VALUES (?,?,?,?,?)", (discovery, attempt, checked_at, outcome, detail),
            )
            row = conn.execute(
                "SELECT o.data, a.state, j.snapshot FROM observations o JOIN attempts a ON a.id=o.attempt "
                "JOIN jobs j ON j.id=a.job WHERE o.id=?", (discovery,),
            ).fetchone()
            profile = Profile.model_validate(json.loads(row["snapshot"])["profile"])
            status = assess(
                Offer.model_validate_json(row["data"]), profile, recheck=outcome, result_state=row["state"],
            ).verification
            conn.execute("UPDATE observations SET verification_status=? WHERE id=?", (status, discovery))

    def raw(self, attempt: int) -> bytes | None:
        with self.connect() as conn:
            row = conn.execute("SELECT raw_gzip FROM attempts WHERE id=?", (attempt,)).fetchone()
            return gzip.decompress(row["raw_gzip"]) if row and row["raw_gzip"] is not None else None

    def enrich(self, itinerary: str, source: str, facts: dict) -> int:
        """Append supplemental evidence without editing either the fare or its attribution."""
        with self.connect(write=True) as db:
            return db.execute(
                "INSERT INTO enrichments(itinerary,source,retrieved_at,data) VALUES (?,?,?,?)",
                (itinerary, source, stamp(), json.dumps(facts, allow_nan=False)),
            ).lastrowid
