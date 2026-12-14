import json
import sqlite3
from collections import Counter
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .config import Profile
from .models import Money, Offer, Query, Verification, digest, parse_money
from .providers import Capability
from .search import assess, departure_days, windows
from .store import Store, utcnow

SUCCESS = {"results", "empty"}
TERMINAL = {"completed", "partial", "blocked", "failed", "interrupted", "expired"}


def job_scope(job: sqlite3.Row):
    snapshot = json.loads(job["snapshot"])
    profile = Profile.model_validate(snapshot["profile"])
    return profile, snapshot["origins"], snapshot["destinations"], date.fromisoformat(snapshot["as_of"])


def job_targets(job: sqlite3.Row) -> list[Query] | None:
    snapshot = json.loads(job["snapshot"])
    if "targets" not in snapshot:
        return None
    today = date.fromisoformat(snapshot["as_of"])
    targets = (Query.model_validate(item) for item in snapshot["targets"])
    return [query for query in targets if query.day >= today]


def discovery_outcomes(rows):
    """Reduce ordered attempts to one outcome per query, including paginated responses."""
    discovery = {}
    for row in rows:
        if row["kind"] == "discovery":
            previous = discovery.get(row["query"])
            if row["state"] == "empty" and previous and previous["state"] == "results":
                continue  # End of pagination, earlier pages contained valid results.
            discovery[row["query"]] = row
    return discovery


def coverage(store: Store, job: sqlite3.Row) -> tuple[dict, list[dict]]:
    profile, origins, destinations, today = job_scope(job)
    with store.connect() as conn:
        rows = list(conn.execute(
            "SELECT query,kind,state,request_sent,error FROM attempts WHERE job=? ORDER BY id", (job["id"],),
        ))
    discovery = discovery_outcomes(rows)
    counts = Counter(row["state"] for row in discovery.values())
    successes = sum(counts[status] for status in SUCCESS)
    errors = Counter((row["state"], row["error"]) for row in rows if row["error"])
    targets = job_targets(job)
    days = len(departure_days(profile, today))
    planned = planned_count(job)
    if targets is not None:
        origins = {query.origin for query in targets}
        destinations = {query.destination for query in targets}
        days = len({query.day for query in targets})
        planned = len(targets)
    started = datetime.fromisoformat(job["started_at"] or job["created_at"])
    finished = datetime.fromisoformat(job["finished_at"]) if job["finished_at"] else utcnow()
    return {
        "departure_airports": len(origins), "arrival_airports": len(destinations), "departure_dates": days,
        "configured_departure_dates": (profile.date_through - profile.date_from).days + 1,
        "planned": planned, "attempted": len(discovery), "successful": successes,
        "results": counts["results"], "empty": counts["empty"],
        "failed": len(discovery) - successes - counts["interrupted"] - counts["in_flight"],
        "blocked": counts["blocked"], "invalid": counts["invalid"], "interrupted": counts["interrupted"],
        "in_flight": counts["in_flight"], "deferred": planned - len(discovery),
        "provider_attempts": len(rows),
        "provider_requests": sum(row["request_sent"] == 1 for row in rows),
        "provider_requests_unknown": sum(row["request_sent"] is None for row in rows),
        "verification_requests": sum(row["request_sent"] == 1 and row["kind"] == "verification" for row in rows),
        "coverage_percent": round(100 * successes / planned, 4) if planned else None,
        "duration_seconds": round((finished - started).total_seconds(), 2),
    }, [{"state": state, "message": message, "count": n} for (state, message), n in errors.most_common()]


def offer_rows(store: Store, job: sqlite3.Row, profile: Profile) -> tuple[list[dict], int]:
    with store.connect() as conn:
        rows = conn.execute(
            """SELECT o.*, a.query, a.state, i.discovered_at, i.stable, v.checked_at, v.outcome,
                s.physical_key,s.fare_key,s.event,s.market,s.mode,
                (SELECT old.base_minor FROM observations old JOIN attempts previous ON previous.id=old.attempt
                 WHERE previous.query=a.query AND previous.job<>a.job AND previous.kind='discovery'
                 AND previous.state='results' AND old.itinerary=o.itinerary AND old.currency=o.currency
                 AND old.retrieved_at<o.retrieved_at AND old.base_minor IS NOT NULL
                 AND json_extract(old.data,'$.indicative')=0
                 AND (SELECT fare_key FROM observation_sources WHERE observation=old.id)=s.fare_key
                 ORDER BY old.retrieved_at DESC, old.base_minor ASC LIMIT 1) AS previous_price
               FROM observations o JOIN attempts a ON a.id=o.attempt
                JOIN itineraries i ON i.id=o.itinerary LEFT JOIN verifications v ON v.discovery=o.id
                JOIN observation_sources s ON s.observation=o.id
               WHERE a.job=? AND a.kind='discovery' ORDER BY o.id""", (job["id"],),
        ).fetchall()
    as_of = datetime.fromisoformat(job["finished_at"]) if job["finished_at"] else utcnow()
    cutoff = as_of - timedelta(hours=profile.search.freshness_hours)
    unique: dict[tuple, dict[str, Any]] = {}
    for row in rows:
        offer = Offer.model_validate_json(row["data"])
        recent = datetime.fromisoformat(row["retrieved_at"]) >= cutoff and (
            offer.expires_at is None or as_of < offer.expires_at)
        assessment = assess(offer, profile, recheck=row["outcome"], recent=recent, result_state=row["state"])
        base = offer.comparable_price(profile.currency)
        total = offer.total_price if offer.total_price and offer.total_price.currency == profile.currency else None
        position = parse_money(profile.positioning_costs.get(offer.origin), profile.currency)
        item = {
            "physical_key": row["physical_key"], "fare_key": row["fare_key"], "event": row["event"],
            "mode": row["mode"], "markets": [row["market"]] if row["market"] else [],
            "expired": bool(offer.expires_at and offer.expires_at <= as_of),
            "itinerary_id": row["itinerary"], "stable_identity": bool(row["stable"]), "offer": offer.model_dump(mode="json"),
            "observation_id": row["id"], "raw_attempt_id": row["attempt"], "query_id": row["query"],
            "provider": job["provider"], "job_id": job["id"], "first_discovered_at": row["discovered_at"],
            "retrieved_at": row["retrieved_at"], "last_verification_at": row["checked_at"],
            "recheck": row["outcome"], "verification": assessment.verification, "failed": assessment.failed,
            "unknown": assessment.unknown, "promising": assessment.promising,
            "base_below_budget": assessment.base_below_budget, "base_minor": base.minor if base else None,
            "total_minor": total.minor if total else None, "positioning_minor": position.minor if position else None,
            "base_change_minor": base.minor - row["previous_price"] if (
                base is offer.base_price and base is not None and row["previous_price"] is not None
                and recent and not offer.indicative
                and row["state"] == "results"
            ) else None,
        }
        key = (row["fare_key"] or row["itinerary"], item["base_minor"], item["total_minor"])
        existing = unique.get(key)
        if existing:
            existing["markets"] = item["markets"] = sorted(set(existing["markets"] + item["markets"]))
        if existing is None or rank(item, profile) < rank(existing, profile):
            unique[key] = item
    return sorted(unique.values(), key=lambda item: rank(item, profile)), len(rows)


def rank(item: dict, profile: Profile) -> tuple:
    position = item["positioning_minor"]
    fare = item["total_minor"] if item["total_minor"] is not None else item["base_minor"]
    prefs = profile.preferences
    def outside(field, hours):
        value = item["offer"].get(field)
        return bool(hours and (not value or datetime.fromisoformat(value).hour not in hours))

    return (
        item["expired"], bool(item["failed"]),
        item["verification"] != Verification.VERIFIED, item["verification"] == Verification.INDICATIVE,
        outside("departure", prefs.preferred_departure_hours), outside("arrival", prefs.preferred_arrival_hours),
        fare is None, (fare or 0) + (position or 0), fare or 0,
        item["offer"]["origin"] not in profile.preferred_origins,
        item["offer"]["origin"] not in profile.nearby_origins,
    )


def planned_count(job):
    targets = job_targets(job)
    if targets is not None:
        return len(targets)
    profile, origins, destinations, today = job_scope(job)
    variants = json.loads(job["snapshot"]).get("variants") or [{}]
    return len(origins) * len(destinations) * sum(
        1 for v in variants for _ in windows(profile, today, v.get("monthly", False))
    )


def pareto(items):
    """Keep incomparable products and levels of evidence on separate frontiers."""
    groups = {}
    for item in items:
        offer = item["offer"]
        total = item["total_minor"] is not None
        point = (item["total_minor"] if total else item["base_minor"], offer["duration_minutes"], offer["stops"])
        if item["failed"] or item["expired"] or None in point:
            continue
        group = groups.setdefault((total, item["verification"]), [])
        if any(p != point and all(a <= b for a, b in zip(p, point)) for p, _ in group):
            continue
        group[:] = [(p, oid) for p, oid in group if p == point or not all(a <= b for a, b in zip(point, p))]
        group.append((point, item["observation_id"]))
    return [oid for group in groups.values() for _, oid in group]


def _describe(item: dict, currency: str) -> str:
    offer = Offer.model_validate(item["offer"])
    fare = offer.base_price.text() if offer.base_price else "price/currency unconfirmed"
    if offer.total_price:
        fare += f" displayed / {offer.total_price.text()} total"
    if offer.normalized_price and offer.normalized_price.currency == currency:
        fare += f" · normalized {offer.normalized_price.text()}"
    duration = f"{offer.duration_minutes // 60}h {offer.duration_minutes % 60:02}m" if offer.duration_minutes else "duration unknown"
    numbers = ", ".join(f"{seg.airline}{seg.flight_number}" for seg in offer.segments if seg.airline and seg.flight_number)
    lines = [
        f"- {offer.origin} → {offer.destination} on {offer.departure_day} · {fare} · {duration} · "
        f"{numbers or ', '.join(offer.airlines) or 'flight numbers unknown'} · {item['verification']}"
    ]
    if item["failed"]:
        lines.append("  Does not meet: " + "; ".join(item["failed"]))
    if item["unknown"]:
        lines.append("  Check manually: " + "; ".join(item["unknown"]))
    if item["positioning_minor"] is not None:
        amount = Money(minor=item["positioning_minor"], currency=currency).text()
        lines.append(f"  Configured positioning cost (outside hard limits): {amount}")
    if item["last_verification_at"]:
        lines.append(f"  Last recheck: {item['last_verification_at']} · {item['recheck']}")
    if item["base_change_minor"]:
        amount = Money(minor=abs(item["base_change_minor"]), currency=currency).text()
        direction = "up" if item["base_change_minor"] > 0 else "down"
        lines.append(f"  Displayed fare {direction} {amount} versus previous comparable observation")
    if offer.search_url:
        lines.append(f"  Reproduce search: {offer.search_url}")
    if offer.indicative:
        lines.append(f"  {item['provider']} · cached price, may change · {item['event']} · {', '.join(item['markets'])}")
    return "\n".join(lines)


def results(store: Store, job: sqlite3.Row) -> dict:
    if job["report"]:
        return json.loads(job["report"])
    profile, _, _, _ = job_scope(job)
    counts, errors = coverage(store, job)
    offers, returned = offer_rows(store, job, profile)
    verified = [offer for offer in offers if offer["verification"] == Verification.VERIFIED]
    promising = [offer for offer in offers if offer["promising"] and offer["verification"] != Verification.INDICATIVE]
    alternatives = [offer for offer in offers if not offer["expired"] and
                    offer["verification"] != Verification.VERIFIED and
                    (not offer["promising"] or offer["verification"] == Verification.INDICATIVE)]
    counts.update(
        returned_itineraries=returned, unique_itineraries=len({i["itinerary_id"] for i in offers}),
        unique_offers=len(offers), verified_offers=len(verified),
        base_below_budget=sum(item["base_below_budget"] for item in offers), promising_offers=len(promising),
    )
    top = profile.notifications.max_report_offers
    with store.connect() as conn:
        warnings = [row[0] for row in conn.execute(
            "SELECT DISTINCT json_extract(reason,'$.coverage_warning') AS warning FROM decisions "
            "WHERE job=? AND warning IS NOT NULL", (job["id"],))]
        events = dict(conn.execute(
            "SELECT s.event,count(*) FROM observation_sources s JOIN observations o ON s.observation=o.id "
            "JOIN attempts a ON a.id=o.attempt WHERE a.job=? AND s.mode='cached' GROUP BY s.event", (job["id"],)))
    snapshot = json.loads(job["snapshot"])
    cached = Capability.CACHED in snapshot.get("capabilities", [])
    counts["cached_events"] = events
    counts["missing_cache_coverage"] = counts["empty"] if cached else 0
    progress = "n/a" if counts["coverage_percent"] is None else f"{counts['coverage_percent']:.4f}%"
    scope = f"{counts['departure_airports']} departures × {counts['arrival_airports']} arrivals × {counts['departure_dates']} dates."
    if job_targets(job) is not None or cached or profile.return_from:
        scope = (f"Selected combinations across {counts['departure_airports']} departure airports, "
                 f"{counts['arrival_airports']} arrival airports and {counts['departure_dates']} dates.")
    lines = [
        f"FlyAway · {profile.description} · {job['provider']}", f"Execution {job['id']} · {job['state']} · {job['reason']}",
        f"As of {job['finished_at']} · {counts['duration_seconds']} seconds",
        f"Coverage: {counts['successful']}/{counts['planned']} eligible airport/date combinations ({progress}); "
        f"{scope}",
        f"Attempted {counts['attempted']}: {counts['results']} with results, {counts['empty']} empty, "
        f"{counts['failed']} failed ({counts['blocked']} blocked, {counts['invalid']} invalid), "
        f"{counts['interrupted']} interrupted. Deferred {counts['deferred']}.",
        f"Provider attempts: {counts['provider_attempts']}; {counts['provider_requests']} known requests "
        f"({counts['verification_requests']} rechecks), {counts['provider_requests_unknown']} uncertain. "
        f"Itinerary rows {returned}; unique {len(offers)}; within displayed-price budget {counts['base_below_budget']}; "
        f"promising {len(promising)}; verified {len(verified)}.",
        _describe(verified[0], profile.currency) if verified else
        "No verified matching offers were found within the successfully searched combinations.",
    ]
    if cached:
        lines.append("Cached indications only; prices may change. Empty results mean missing cache coverage. "
                     "Coverage counts requests by market/window, not every date within each window.")
    if promising:
        lines.extend(["Promising offers — check the missing requirements:", *(
            _describe(item, profile.currency) for item in promising[:top]
        )])
    if not verified and alternatives:
        lines.extend(["Other cheapest alternatives in this execution:", *(
            _describe(item, profile.currency) for item in alternatives[:top]
        )])
    changes = [item for item in offers if item["base_change_minor"]]
    if changes:
        lines.extend(["Observed price changes:", *(_describe(item, profile.currency) for item in changes[:top])])
    if errors:
        lines.append("Provider errors: " + "; ".join(f"{item['message']} × {item['count']}" for item in errors))
    lines.extend(warnings)
    result = {
        "scheduling_warnings": warnings,
        "provider": job["provider"], "pareto_observations": pareto(offers),
        "awaiting_verification": [o["observation_id"] for o in offers if o["promising"] and not o["expired"]],
        "id": job["id"], "profile": job["profile"], "status": job["state"], "reason": job["reason"],
        "as_of": job["finished_at"], "coverage": counts, "errors": errors,
        "best_verified": verified[0] if verified else None, "promising": promising[:top],
        "alternatives": alternatives[:top], "price_changes": changes[:top], "text": "\n".join(lines),
    }
    return _publish(store, job, profile, result, verified)


def _publish(store: Store, job: sqlite3.Row, profile: Profile, report: dict, verified: list[dict]) -> dict:
    config = profile.notifications
    ids = []
    with store.connect(write=True) as conn:
        previous = conn.execute("SELECT report FROM jobs WHERE id=?", (job["id"],)).fetchone()
        if previous is None:
            return {**report, "notifications": []}
        if previous["report"]:
            return json.loads(previous["report"])
        report_time = datetime.fromisoformat(job["finished_at"])
        timezone = ZoneInfo(json.loads(job["snapshot"])["timezone"])

        def publish(kind: str, item: str, price: int | None, text: str) -> None:
            key = digest([job["id"], kind, item])
            conn.execute(
                "INSERT INTO notifications VALUES (?,?,?,?,?,?,?,?,?,?)",
                (key, job["profile"], job["id"], kind, item, price, job["finished_at"],
                 config.channel, "local" if config.channel == "local" else "pending", text),
            )
            ids.append({"id": key, "kind": kind, "channel": config.channel})

        if config.summary_every_days and job["state"] != "expired":
            last_summary = conn.execute(
                "SELECT max(created_at) FROM notifications WHERE profile=? AND kind='summary'", (job["profile"],),
            ).fetchone()[0]
            local_day = report_time.astimezone(timezone).date()
            last_day = datetime.fromisoformat(last_summary).astimezone(timezone).date() if last_summary else None
            if last_day is None or (local_day - last_day).days >= config.summary_every_days:
                publish("summary", "summary", None, report["text"])
        if config.verified_alerts and report_time >= utcnow() - timedelta(hours=profile.search.freshness_hours):
            threshold = parse_money(config.material_price_change, profile.currency).minor
            for item in verified:
                identity = digest([
                    job["provider"], item["itinerary_id"], profile.currency,
                    profile.adults, profile.cabin, profile.baggage.model_dump(),
                ])
                price = item["total_minor"]
                previous_price = conn.execute(
                    "SELECT total_minor FROM notifications WHERE profile=? AND kind='verified_alert' AND item=? "
                    "ORDER BY created_at DESC LIMIT 1", (job["profile"], identity),
                ).fetchone()
                if previous_price is None or (
                    price != previous_price[0] and abs(price - previous_price[0]) >= threshold
                ):
                    publish("verified_alert", identity, price, "Confirmed price alert\n" + _describe(item, profile.currency))
        report["notifications"] = ids
        conn.execute("UPDATE jobs SET report=? WHERE id=?", (json.dumps(report), job["id"]))
    return report
