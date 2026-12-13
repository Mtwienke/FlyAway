import json
import os
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

RESEARCH_ZONE = ZoneInfo("Europe/Berlin")

# A later empty response supersedes a priced response; a later error does not.
# Keep the newest attempt's status as well as the response used for pricing.
DAILY_FARES = """
WITH discovery AS (
    SELECT a.id, a.state, a.finished_at, j.profile, j.provider, j.id AS job_id,
           json_extract(q.data, '$.origin') AS origin,
           json_extract(q.data, '$.destination') AS destination,
           json_extract(q.data, '$.day') AS departure_day,
           research_day(a.finished_at) AS research_day
    FROM attempts a
    JOIN jobs j ON j.id = a.job
    JOIN queries q ON q.id = a.query
    WHERE a.kind = 'discovery' AND a.finished_at IS NOT NULL
      AND json_extract(q.data, '$.adults') = 1
      AND coalesce(json_extract(q.data, '$.children'),0) = 0
      AND coalesce(json_extract(q.data, '$.infants'),0) = 0
      AND json_extract(q.data, '$.return_day') IS NULL
      AND json_extract(q.data, '$.market') IS NULL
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
    WINDOW route_day AS (PARTITION BY provider, origin, destination, departure_day, research_day)
)
SELECT a.provider, a.profile, a.job_id, a.id AS attempt_id, a.origin, a.destination,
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
WHERE a.position = 1
ORDER BY a.provider, a.research_day, a.departure_day, a.origin, a.destination
"""


def berlin_day(timestamp: str) -> str:
    return datetime.fromisoformat(timestamp).astimezone(RESEARCH_ZONE).date().isoformat()


def snapshot(path: Path) -> dict:
    captured_at = datetime.now(UTC).isoformat()
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=15)) as db:
        db.row_factory = sqlite3.Row
        db.create_function("research_day", 1, berlin_day, deterministic=True)
        rows = [dict(row) for row in db.execute(DAILY_FARES)]

    for row in rows:
        segments = json.loads(row.pop("segments") or "[]")
        row["flights"] = " / ".join(
            f"{segment.get('airline') or ''}{segment['flight_number']}"
            for segment in segments if segment.get("flight_number")
        )
    return {"exported_at": captured_at, "rows": rows}


if __name__ == "__main__":
    db_path = Path(os.environ.get("FLYAWAY_DB", "/data/flyaway.sqlite"))
    json.dump(snapshot(db_path), sys.stdout, separators=(",", ":"), allow_nan=False)
    print()
