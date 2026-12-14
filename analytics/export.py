import fcntl
import json
import os
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo

RESEARCH_ZONE = ZoneInfo("Europe/Berlin")

# A later empty response supersedes a priced response; a later error does not.
# Keep the newest attempt's status as well as the response used for pricing.
DISCOVERY = """
WITH discovery AS (
    SELECT a.id, a.query, a.state, a.finished_at, j.profile, j.provider, j.id AS job_id,
           json_extract(j.snapshot, '$.profile.budget') AS budget,
           json_extract(j.snapshot, '$.profile.positioning_costs.' || json_extract(q.data, '$.origin')) AS positioning,
           json_extract(q.data, '$.origin') AS origin,
           json_extract(q.data, '$.destination') AS destination,
           json_extract(q.data, '$.day') AS departure_day,
           json_extract(q.data, '$.through') AS through_day,
           json_extract(q.data, '$.market') AS market,
           research_day(a.finished_at) AS research_day
    FROM attempts a
    JOIN jobs j ON j.id = a.job
    JOIN queries q ON q.id = a.query
    WHERE a.kind = 'discovery' AND a.finished_at IS NOT NULL
      AND json_extract(q.data, '$.adults') = 1
      AND coalesce(json_extract(q.data, '$.children'),0) = 0
      AND coalesce(json_extract(q.data, '$.infants'),0) = 0
      AND json_extract(q.data, '$.return_day') IS NULL
      AND json_extract(q.data, '$.cabin') = 'economy'
      AND json_extract(q.data, '$.currency') = 'EUR'
), ranked AS (
    SELECT *,
           ROW_NUMBER() OVER (route_day
               ORDER BY (state IN ('results', 'empty')) DESC, finished_at DESC, id DESC
           ) AS position,
           FIRST_VALUE(state) OVER (route_day
               ORDER BY finished_at DESC, id DESC
           ) AS latest_attempt_state
    FROM discovery
    WINDOW route_day AS (PARTITION BY provider, market, origin, destination, departure_day, through_day, research_day)
)
"""

DAILY_FARES = DISCOVERY + """
SELECT a.provider, a.profile, a.job_id, a.id AS attempt_id, a.origin, a.destination, a.budget, a.positioning,
       a.departure_day, a.research_day, a.latest_attempt_state,
       COALESCE(o.retrieved_at, a.finished_at) AS searched_at,
       CASE
           WHEN o.id IS NOT NULL THEN 'priced'
           WHEN a.state = 'results' THEN 'no_eligible_fare'
           ELSE a.state
       END AS status,
       o.base_minor AS price_minor, o.itinerary AS itinerary_id,
       json_extract(o.data, '$.duration_minutes') AS duration_minutes,
       json_extract(o.data, '$.search_url') AS search_url,
       json_extract(o.data, '$.segments') AS segments
FROM ranked a
LEFT JOIN observations o ON o.id = (
    SELECT candidate.id
    FROM observations candidate
    WHERE candidate.attempt = a.id AND a.state = 'results'
      AND candidate.currency = 'EUR' AND candidate.base_minor IS NOT NULL
      AND COALESCE(json_extract(candidate.data, '$.indicative'), 0) = 0
      AND json_extract(candidate.data, '$.duration_minutes') BETWEEN 0 AND 2400
      AND json_extract(candidate.data, '$.origin') = a.origin
      AND json_extract(candidate.data, '$.destination') = a.destination
      AND json_extract(candidate.data, '$.departure_day') = a.departure_day
    ORDER BY candidate.base_minor, json_extract(candidate.data, '$.duration_minutes'), candidate.id
    LIMIT 1
)
WHERE a.position = 1 AND a.market IS NULL AND a.through_day IS NULL
ORDER BY a.provider, a.research_day, a.departure_day, a.origin, a.destination
"""

# A month lookup is evidence only for dates actually returned. Include every
# successful page of the winning search, even if its final page was empty.
CACHED_FARES = DISCOVERY + """
, indications AS (
    SELECT a.provider, a.market, a.profile, a.job_id, p.id AS attempt_id, a.origin, a.destination, a.budget, a.positioning,
           a.departure_day AS window_start, coalesce(a.through_day, a.departure_day) AS window_end,
           json_extract(o.data, '$.departure_day') AS departure_day, a.research_day, a.latest_attempt_state,
           o.retrieved_at AS searched_at, 'priced' AS status, o.base_minor AS price_minor, o.itinerary AS itinerary_id,
           json_extract(o.data, '$.duration_minutes') AS duration_minutes,
           json_extract(o.data, '$.search_url') AS search_url, json_extract(o.data, '$.segments') AS segments,
           ROW_NUMBER() OVER (
               PARTITION BY a.provider, a.market, a.origin, a.destination, a.research_day,
                            json_extract(o.data, '$.departure_day')
               ORDER BY o.base_minor, json_extract(o.data, '$.duration_minutes'), o.id
           ) AS price_rank
    FROM ranked a
    LEFT JOIN {usage} u ON u.attempt = a.id
    JOIN attempts p ON p.job = a.job_id AND p.query = a.query AND p.kind = 'discovery' AND p.state = 'results'
        AND (p.id = a.id OR (u.page > 1 AND p.id < a.id AND research_day(p.finished_at) = a.research_day))
    JOIN observations o ON o.attempt = p.id
    WHERE a.position = 1 AND a.market IS NOT NULL AND a.state IN ('results', 'empty')
      AND o.currency = 'EUR' AND o.base_minor > 0 AND json_extract(o.data, '$.indicative') = 1
      AND json_extract(o.data, '$.duration_minutes') BETWEEN 1 AND 2400
      AND json_extract(o.data, '$.origin') = a.origin AND json_extract(o.data, '$.destination') = a.destination
      AND json_extract(o.data, '$.departure_day') BETWEEN a.departure_day AND coalesce(a.through_day, a.departure_day)
      AND (json_extract(o.data, '$.expires_at') IS NULL
           OR julianday(json_extract(o.data, '$.expires_at')) > julianday(o.retrieved_at))
)
SELECT * FROM indications WHERE price_rank = 1 ORDER BY provider, market, research_day, departure_day, origin, destination
"""


def berlin_day(timestamp: str) -> str:
    return datetime.fromisoformat(timestamp).astimezone(RESEARCH_ZONE).date().isoformat()


def monitoring(db, config):
    from flyaway.batches import evaluation_reports

    trial = config.evaluation
    schedule = config.default_schedule
    pending = [dict(r) for r in db.execute("""
        SELECT profile,provider,state,reason,json_extract(snapshot,'$.connection.retry_at') AS retry_at
        FROM jobs WHERE state IN ('queued','running') ORDER BY created_at
    """)]
    return {
        "synthetic": trial.discovery_provider == "demo-cache",
        "start": str(trial.start), "end": str(trial.end), "profiles": trial.profiles,
        "timezone": schedule.timezone, "time": schedule.daily_time.strftime("%H:%M"),
        "budgets": trial.shadow_budgets, "pending": pending,
        "reports": evaluation_reports(db, trial),
    }


def snapshot(path: Path, config=None) -> dict:
    captured_at = datetime.now(UTC).isoformat()
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=15)) as db:
        db.row_factory = sqlite3.Row
        db.create_function("research_day", 1, berlin_day, deterministic=True)
        db.execute("BEGIN")
        rows = [dict(row) for row in db.execute(DAILY_FARES)]
        # Older snapshots predate the per-request ledger and only support single pages.
        version = db.execute("PRAGMA user_version").fetchone()[0]
        usage = "request_usage" if version >= 3 else "(SELECT id AS attempt, 1 AS page FROM attempts)"
        cached = [dict(row) for row in db.execute(CACHED_FARES.format(usage=usage))]
        monitor = monitoring(db, config) if config and config.evaluation else None

    for row in rows + cached:
        row.pop("price_rank", None)
        segments = json.loads(row.pop("segments") or "[]")
        row["flights"] = " / ".join(
            f"{segment.get('airline') or ''}{segment['flight_number']}"
            for segment in segments if segment.get("flight_number")
        )
    return {"exported_at": captured_at, "rows": rows, "cached": cached, "monitor": monitor}


def publish(database: Path, target: Path, config) -> None:
    """Serialize with manual refreshes. Replace only after a successful complete export."""
    target.parent.mkdir(parents=True, exist_ok=True)
    with (target.parent / ".refresh.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = snapshot(database, config)
        with NamedTemporaryFile("w", dir=target.parent, prefix=".fares-", delete=False) as output:
            temporary = Path(output.name)
            try:
                json.dump(data, output, separators=(",", ":"), allow_nan=False)
                output.close()
                temporary.chmod(0o644)
                temporary.replace(target)
            finally:
                temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    db_path = Path(os.environ.get("FLYAWAY_DB", "/data/flyaway.sqlite"))
    config = None
    if directory := os.getenv("FLYAWAY_CONFIG"):
        from flyaway.config import load_config
        config, _ = load_config(Path(directory))
    json.dump(snapshot(db_path, config), sys.stdout, separators=(",", ":"), allow_nan=False)
    print()
