"""Time-bounded daily comparison. Only the ordinary live plan can issue live requests."""

import json
import math
from collections import Counter, defaultdict
from copy import deepcopy
from datetime import UTC, datetime, time

from .models import Money
from .providers import Capability
from .report import TERMINAL, coverage, job_scope, offer_rows, planned_count
from .store import utcnow


def daily_scopes(trial, snapshots, local_date, zone, live, scheduled):
    """Keep normal manual jobs and dates outside the trial on their original transport."""
    active = scheduled and trial.start <= local_date <= trial.end
    if active:
        sizes = {name: min(planned_count({"snapshot": json.dumps(scope)}), scope["profile"]["search"]["max_requests"])
                 for name, scope in snapshots.items()}
        shares = trial.allocations(sizes)
        start = datetime.combine(trial.start, time.min, zone).astimezone(UTC).isoformat()
    for name, scope in snapshots.items():
        if active:
            trial_info = {"day": str(local_date), "start_utc": start, "balance_coverage": trial.balance_coverage}
            # Keep cached discovery from consuming the profile's daily live notification.
            cached = deepcopy(scope["profile"])
            cached["providers"] = [trial.discovery_provider]
            cached["notifications"].update(summary_every_days=0, verified_alerts=False)
            yield name, trial.discovery_provider, {**scope, "profile": cached, "evaluation": trial_info}
            scope["evaluation"] = {**trial_info, "shares": shares[name]}
            scope["profile"]["search"]["optimization"].update(strategy="shadow", verify_cached=True)
        scope["profile"]["providers"] = [live]
        yield name, live, scope


def _brief(item):
    offer = item["offer"]
    return {
        "route": f"{offer['origin']}–{offer['destination']}", "day": offer["departure_day"],
        "price_minor": item["base_minor"], "minutes": offer["duration_minutes"],
        "provider": item["provider"], "markets": item["markets"], "observation": item["observation_id"],
        "status": item["verification"], "comparison": item["recheck"], "change_minor": item["base_change_minor"],
    }


def _fare_lines(title, rows, currency):
    if not rows:
        return [f"{title}: none observed"]
    lines = [title + ":"]
    for row in rows:
        market = ", ".join(row["markets"])
        price = Money(minor=row["price_minor"], currency=currency).text()
        detail = row["comparison"] or row["status"]
        if row["change_minor"] and row["change_minor"] < 0:
            detail += " · down " + Money(minor=-row["change_minor"], currency=currency).text()
        lines.append(f"  {row['route']} {row['day']} · {price} · {detail} {market}".rstrip())
    return lines


def consolidated(store, jobs):
    """Score only the same job's actual responses. Never borrow tomorrow's evidence."""
    states = {j["id"]: j["state"] for j in jobs}
    pending = [j for j in jobs if j["state"] not in TERMINAL]
    if pending:
        retries = {j["id"]: json.loads(j["snapshot"]).get("connection", {}).get("retry_at") for j in pending}
        poll = 10
        if all(retries.values()):
            delay = (datetime.fromisoformat(min(retries.values())) - utcnow()).total_seconds()
            poll = max(poll, min(900, math.ceil(delay)))
        return {"provisional": True, "states": states, "retry_at": retries, "poll_seconds": poll}
    currency = job_scope(jobs[0])[0].currency
    lines = ["FlyAway · consolidated monitoring", "Displayed prices; verify baggage, availability and checkout."]
    summaries, live, cached, valid, targets = [], [], [], set(), set()
    arms = defaultdict(set)
    warnings = defaultdict(set)
    top = defaultdict(list)
    completed_routes = set()
    day = json.loads(jobs[0]["snapshot"])["as_of"]
    lines[0] += f" · {day}"
    for job in jobs:
        snapshot = json.loads(job["snapshot"])
        day = snapshot.get("evaluation", {}).get("day", day)
        profile = job_scope(job)[0]
        if profile.currency != currency:
            raise ValueError("A consolidated comparison requires one currency")
        is_cache = Capability.CACHED in snapshot.get("capabilities", [])
        counts, errors = coverage(store, job)
        with store.connect() as db:
            attempts = {r["query"]: r for r in db.execute(
                "SELECT a.query,a.state,q.data FROM attempts a JOIN queries q ON q.id=a.query "
                "WHERE a.job=? AND a.kind='discovery' ORDER BY a.id", (job["id"],))}
            if not is_cache:
                for key, attempt in attempts.items():
                    if attempt["state"] in {"results", "empty"}:
                        valid.add((job["id"], key))
                        q = json.loads(attempt["data"])
                        completed_routes.add((q["origin"], q["destination"], q["day"]))
                for row in db.execute(
                    "SELECT shadow,query,position,data,reason FROM decisions WHERE job=? AND shadow>=2 "
                    "AND position IS NOT NULL ORDER BY shadow,position", (job["id"],)):
                    budget = row["shadow"]
                    arms[budget].add((job["id"], row["query"]))
                    detail = json.loads(row["reason"])
                    if detail["coverage_warning"]:
                        warnings[budget].add(detail["coverage_warning"])
                    if row["position"] == 1:
                        q = json.loads(row["data"])
                        top[budget].append(f"{q['origin']}–{q['destination']} {q['day']} ({detail['why']})")
        offers, returned = offer_rows(store, job, profile)
        delays = snapshot.get("connection", {}).get("deferrals", 0)
        summaries.append({"id": job["id"], "profile": job["profile"], "provider": job["provider"],
                          "state": job["state"], "reason": job["reason"], "coverage": counts,
                          "rows": returned, "errors": errors, "connection_delays": delays})
        lines.append(f"{job['profile']} · {job['provider']}: {counts['provider_requests']} requests, "
                     f"{counts['successful']}/{counts['planned']} valid, {counts['deferred']} deferred, "
                     f"{counts['empty']} empty, {counts['failed']} failed, {returned} rows · {job['state']}")
        if delays:
            lines.append(f"  Deferred {delays} time(s) for connectivity")
        if job["state"] != "completed":
            lines.append("  " + (job["reason"] or job["state"]))
        for item in offers:
            attempt = attempts.get(item["query_id"])
            if not attempt or attempt["state"] != "results" or item["expired"] or item["base_minor"] is None:
                continue
            if not item["offer"]["duration_minutes"] or any(
                failure != "displayed price exceeds budget" for failure in item["failed"]
            ):
                continue
            (cached if is_cache else live).append(item)
            if not is_cache and item["base_below_budget"]:
                targets.add((job["id"], item["query_id"]))

    def key(item):
        o = item["offer"]
        return o["origin"], o["destination"], o["departure_day"]

    live.sort(key=lambda i: i["base_minor"])
    cached.sort(key=lambda i: i["base_minor"])
    live_prices = {(key(i), i["base_minor"]) for i in live}
    sections = {
        "live": live,
        "cached": cached,
        "cached_only": [i for i in cached if key(i) in completed_routes and (key(i), i["base_minor"]) not in live_prices],
        "same_price": [i for i in cached if (key(i), i["base_minor"]) in live_prices],
        "corroborated": [i for i in cached if i["recheck"] == "corroborated"],
        "reductions": [i for i in live if (i["base_change_minor"] or 0) < 0],
    }
    labels = {"live": "Lowest live search fares", "cached": "Cached indications (may change)",
              "cached_only": "Cached price not seen on a valid live route/date search",
              "same_price": "Same displayed price on the same route/date (itinerary may differ)",
              "corroborated": "Independently corroborated itinerary and displayed price",
              "reductions": "Live displayed price reductions"}
    highlights = {name: [_brief(i) for i in items[:5]] for name, items in sections.items()}
    if cached:
        lines.append("Aviasales · indicative only. Empty monthly windows mean missing cache coverage.")
    for name, rows in highlights.items():
        lines.extend(_fare_lines(labels[name], rows, currency))
    best = live[0]["base_minor"] if live else None
    shadows = {}
    for budget, selected in sorted(arms.items()):
        matches = [i for i in live if (i["job_id"], i["query_id"]) in selected]
        lowest = matches[0]["base_minor"] if matches else None
        shadows[budget] = {
            "selected": len(selected), "observed": len(selected & valid), "unknown": len(selected - valid),
            "target_queries": len(selected & targets), "missed_observed_target_queries": len(targets - selected),
            "best_minor": lowest, "regret_minor": lowest - best if lowest is not None else None,
            "examples": top[budget], "warnings": sorted(warnings[budget]),
        }
        price = Money(minor=lowest, currency=currency).text() if lowest is not None else "unknown"
        lines.append(f"Shadow {budget}: {len(selected)} selected, {len(selected - valid)} unknown, "
                     f"{len(selected & targets)}/{len(targets)} observed budget hits · best {price}")
        lines.append("  " + ", ".join(top[budget]))
    return {"provisional": False, "day": day, "states": states, "currency": currency, "jobs": summaries,
            "offers": highlights, "offer_counts": {k: len(v) for k, v in sections.items()},
            "comparisons": Counter(i["recheck"] or "unchecked" for i in cached),
            "live_target_queries": len(targets), "best_live_minor": best, "shadow": shadows, "text": "\n".join(lines)}
