"""Time-bounded daily comparison. Only the ordinary live plan can issue live requests."""

import json
import math
from collections import Counter, defaultdict
from copy import deepcopy
from datetime import UTC, datetime, time

from .models import Money, Verification, parse_money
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


def outcome(jobs, skipped):
    states = {job["state"] for job in jobs}
    if not jobs:
        if not skipped:
            return "skipped"
        if all(reason.endswith(": expired") for reason in skipped):
            return "expired"
        return "blocked" if any(reason.endswith(": provider_paused") for reason in skipped) else "failed"
    if states == {"expired"}:
        return "expired"
    unavailable = {"blocked", "failed", "interrupted", "expired"}
    if not any(j["coverage"]["successful"] for j in jobs):
        return "blocked" if "blocked" in states else "failed"
    if skipped or states & unavailable or any(not j["coverage"]["successful"] for j in jobs):
        return "degraded"
    return "completed" if states == {"completed"} else "partial"


def consolidated(store, jobs, *, skipped=(), day=None, evaluation=False):
    """Score only the same job's actual responses. Never borrow tomorrow's evidence."""
    states = {j["id"]: j["state"] for j in jobs}
    scenario = json.loads(jobs[0]["snapshot"]).get("simulation") if jobs else None
    pending = [j for j in jobs if j["state"] not in TERMINAL]
    if pending:
        retries = {j["id"]: json.loads(j["snapshot"]).get("connection", {}).get("retry_at") for j in pending}
        poll = 10
        if all(retries.values()):
            delay = (datetime.fromisoformat(min(retries.values())) - utcnow()).total_seconds()
            poll = max(poll, min(900, math.ceil(delay)))
        return {"provisional": True, "states": states, "retry_at": retries, "poll_seconds": 1 if scenario else poll}
    skipped = list(skipped)
    if not jobs:
        status = outcome([], skipped)
        return {"provisional": False, "day": day, "status": status, "states": {}, "jobs": [],
                "skipped": skipped, "shadow": {}, "live_target_queries": 0, "best_live_minor": None,
                "signals": {}, "offers": {"live": [], "cached": []},
                "text": "\n".join([f"FlyAway · {day} · {status}", *skipped])}
    currency = job_scope(jobs[0])[0].currency
    lines = ["FlyAway · consolidated monitoring", "Displayed prices; verify baggage, availability and checkout."]
    summaries, live, cached, valid, targets = [], [], [], set(), set()
    arms = defaultdict(set)
    warnings = defaultdict(set)
    top = defaultdict(list)
    completed_routes = set()
    first = json.loads(jobs[0]["snapshot"])
    day = day or first.get("evaluation", {}).get("day", first["as_of"])
    lines[0] += f" · {day}"
    if scenario:
        lines[0] = f"SIMULATED · {scenario} · " + lines[0]
    unscored, verified, drops = [], [], []
    for job in jobs:
        snapshot = json.loads(job["snapshot"])
        profile = job_scope(job)[0]
        if profile.currency != currency:
            raise ValueError("A consolidated comparison requires one currency")
        is_cache = Capability.CACHED in snapshot.get("capabilities", [])
        if evaluation and not is_cache and "shares" not in snapshot.get("evaluation", {}):
            unscored.append(job["profile"])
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
                          "mode": "cached" if is_cache else "live", "source": job["source"],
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
                if item["verification"] == Verification.VERIFIED and profile.notifications.verified_alerts:
                    verified.append(item)
            threshold = parse_money(profile.notifications.material_price_change, profile.currency).minor
            if not is_cache and (item["base_change_minor"] or 0) <= -max(1, threshold):
                drops.append(item)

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
    # A full-budget comparison would be biased if one profile was searched
    # manually before its shadow decisions existed.
    if unscored:
        lines.append("Shadow comparison unavailable: reused unscored live work for " + ", ".join(unscored))
    for budget, selected in sorted(arms.items()) if not unscored else ():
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
    status = outcome(summaries, skipped)
    lines.insert(1, f"Monitoring: {status}")
    lines.extend(skipped)
    return {"provisional": False, "day": day, "states": states, "currency": currency, "jobs": summaries,
            "status": status, "skipped": skipped, "unscored_profiles": unscored,
            "synthetic": bool(scenario), "scenario": scenario,
            "signals": {"verified": len(verified), "material_drops": len(drops)},
            "offers": highlights, "offer_counts": {k: len(v) for k, v in sections.items()},
            "comparisons": Counter(i["recheck"] or "unchecked" for i in cached),
            "live_target_queries": len(targets), "best_live_minor": best, "shadow": shadows, "text": "\n".join(lines)}
