"""Read-only, repeatable inventory and descriptive statistics for a FlyAway database."""

import argparse
import hashlib
import json
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from statistics import median, quantiles


@contextmanager
def readonly(path: Path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=15)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        yield db


def inventory(db):
    if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("Database integrity check failed")
    tables = {}
    for name, sql in db.execute("SELECT name,sql FROM sqlite_master WHERE type='table' ORDER BY name"):
        checksum = hashlib.sha256()
        count = 0
        quoted = name.replace('"', '""')
        for row in db.execute(f'SELECT * FROM "{quoted}" ORDER BY rowid'):
            # Include NULLs, order, exact timestamps, and hashes of compressed raw bodies.
            record = [hashlib.sha256(v).hexdigest() if isinstance(v, bytes) else v for v in row]
            checksum.update((json.dumps(record, separators=(",", ":")) + "\n").encode())
            count += 1
        tables[name] = {"rows": count, "sha256": checksum.hexdigest(), "schema": sql}
    return {"version": db.execute("PRAGMA user_version").fetchone()[0], "tables": tables}


def distribution(values):
    if not values:
        return None
    low, mid, high = quantiles(values, n=4, method="inclusive") if len(values) > 1 else values * 3
    return dict(n=len(values), minimum=min(values), p25=low, median=mid, p75=high, maximum=max(values),
                mad=median(abs(v - mid) for v in values))


def analyze(db):
    """Compare consecutive successful discovery responses to the same full request."""
    jobs = Counter()
    for profile, state in db.execute("SELECT profile,state FROM jobs"):
        jobs[f"{profile}:{state}"] += 1
    attempts = Counter()
    sent = Counter()
    daily = Counter()
    routes = defaultdict(list)
    route_states = defaultdict(Counter)
    queries, days, fares, itineraries = set(), set(), set(), set()
    rows = duplicates = missing_money = priced = discounted = 0
    previous, seen_at, deltas, gaps = {}, {}, [], []
    transitions = Counter()
    prices, best = [], {}
    valid, unpriced, unstable = 0, 0, 0
    providers = Counter()
    for a in db.execute("""
        SELECT a.id,a.started_at,a.finished_at,a.kind,a.request_sent,a.state,q.data,j.provider
        FROM attempts a JOIN queries q ON q.id=a.query JOIN jobs j ON j.id=a.job
        ORDER BY a.finished_at,a.id
    """):
        q = json.loads(a["data"])
        route = f"{q['origin']}-{q['destination']}"
        day = q["day"]
        days.add(day)
        key = (a["provider"], json.dumps(q, sort_keys=True))
        queries.add(key)
        routes[route]
        route_states[route][a["state"]] += 1
        providers[a["provider"]] += 1
        attempts[f"{a['kind']}:{a['state']}"] += 1
        daily[a["started_at"][:10]] += 1
        sent[{1: "sent", 0: "unsent", None: "unknown"}[a["request_sent"]]] += 1
        valid += a["state"] in ("results", "empty")
        current, quotes, comparable = set(), set(), []
        for o in db.execute("""
            SELECT o.*,i.stable FROM observations o JOIN itineraries i ON i.id=o.itinerary WHERE attempt=?
        """, (a["id"],)):
            rows += 1
            data = json.loads(o["data"])
            missing_money += o["base_minor"] is None
            cached = data.get("indicative")
            unstable += not o["stable"]
            itineraries.add(o["itinerary"])
            if o["stable"]:
                current.add(o["itinerary"])
            # Quote proxy, not a count of distinct bookable products or volatile link IDs.
            quote = (o["itinerary"], o["currency"], o["base_minor"], o["total_minor"], q["cabin"],
                     q["adults"], data.get("booking_provider"), data.get("fare_family"),
                     json.dumps(data.get("baggage"), sort_keys=True))
            if quote in quotes:
                duplicates += 1
                continue
            quotes.add(quote)
            fares.add(quote)
            if (not cached and a["kind"] == "discovery" and a["state"] == "results"
                    and o["currency"] == "EUR" and o["base_minor"] is not None
                    and q["adults"] == 1 and q["cabin"] == "economy" and not q.get("return_day")
                    and not q.get("children") and not q.get("infants")
                    and 0 < (data.get("duration_minutes") or 0) <= 2400):
                price = o["base_minor"]
                priced += 1
                discounted += price <= 35000
                comparable.append(price)
                prices.append(price)
                routes[route].append(price)
                best[route, day] = min(price, best.get((route, day), price))
        if a["kind"] != "discovery" or not a["finished_at"]:
            continue
        now = datetime.fromisoformat(a["finished_at"])
        if key in seen_at:
            gaps.append((now - seen_at[key]).total_seconds())
        seen_at[key] = now
        if a["state"] not in ("results", "empty") or q.get("market"):
            continue
        cheapest = min(comparable, default=None)
        unpriced += cheapest is None
        if key in previous:
            old, prior_price = previous[key]
            transitions.update(pairs=1, additions=len(current - old), absent=len(old - current),
                               with_additions=int(bool(current - old)), with_absences=int(bool(old - current)))
            if cheapest is not None and prior_price is not None:
                deltas.append(cheapest - prior_price)
        previous[key] = current, cheapest
    span = db.execute("SELECT min(retrieved_at),max(retrieved_at) FROM observations").fetchone()
    n = sum(attempts.values())
    return {
        "jobs": sum(jobs.values()), "jobs_by_profile_status": jobs, "observation_span_utc": list(span),
        "attempts": n, "attempt_outcomes": attempts, "provider_attempts": providers, "transmission": sent,
        "valid_attempts": valid, "valid_fraction": valid / n if n else None, "daily_attempts_utc": daily,
        "observations": rows, "itinerary_ids": len(itineraries), "unstable_rows": unstable,
        "distinct_quote_proxies": len(fares), "same_response_duplicate_quotes": duplicates,
        "missing_normalized_base": missing_money, "attempted_routes": len(routes), "departure_dates": len(days),
        "distinct_provider_queries": len(queries), "revisit_seconds": distribution(gaps),
        "valid_live_discoveries_without_comparable": unpriced, "itinerary_turnover": transitions,
        "live_economy_one_adult_one_way_up_to_40h_eur_minor": distribution(prices),
        "within_350_displayed_rows": discounted, "eligible_rows_per_confirmed_call": (
            priced / sent["sent"] if sent["sent"] and not sent["unknown"] else None),
        "consecutive_minimum_changes": sum(bool(d) for d in deltas),
        "absolute_minimum_delta_minor": distribution([abs(d) for d in deltas]),
        "cheapest": sorted((amount, *k) for k, amount in best.items())[:10],
        "route_eur_minor": {k: distribution(v) for k, v in sorted(routes.items())},
        "route_outcomes": dict(sorted(route_states.items())),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--inventory", action="store_true")
    args = parser.parse_args()
    with readonly(args.database) as db:
        print(json.dumps(inventory(db) if args.inventory else analyze(db), indent=2))
