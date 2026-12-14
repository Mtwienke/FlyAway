"""Translate the immutable job scope and persisted evidence into scheduling decisions."""

import json
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timedelta
from itertools import groupby

from .matching import similarity
from .models import Offer, Query
from .providers import Capability
from .requests import usage
from .scheduling import STRATEGIES, Context, Decision, History, Selection
from .search import assess, plan
from .store import stamp, utcnow


def load_history(db, provider, profile, before, *, arm=None, start=None):
    # Each budget starts with the same prior data. Once the trial begins, it
    # can learn only from live queries that its own earlier plans selected.
    rows = db.execute("""
        SELECT a.id,a.finished_at,a.state,q.data,o.base_minor,o.currency,o.itinerary,
               s.fare_key,s.event,s.expires_at
        FROM attempts a JOIN queries q ON q.id=a.query
        LEFT JOIN observations o ON o.attempt=a.id
        LEFT JOIN observation_sources s ON s.observation=o.id
        WHERE q.provider=? AND q.profile=? AND a.kind='discovery' AND a.finished_at<?
        AND (? IS NULL OR a.finished_at<? OR EXISTS (
            SELECT 1 FROM decisions d WHERE d.job=a.job AND d.query=a.query
             AND d.shadow=? AND d.position IS NOT NULL AND d.decided_at<=a.started_at
        ))
        ORDER BY a.finished_at,a.id
    """, (provider, profile, before.isoformat(), arm, start, arm))
    history = defaultdict(History)
    for _, group in groupby(rows, lambda r: r["id"]):
        batch = list(group)
        first = batch[0]
        query = Query.model_validate_json(first["data"])
        fresh = [r for r in batch if r["itinerary"] and r["event"] not in {"repeat", "expired"}
                 and (not r["expires_at"] or datetime.fromisoformat(r["expires_at"]) > before)]
        prices = [r["base_minor"] for r in fresh if r["currency"] == query.currency and r["base_minor"] is not None]
        history[query].observe(datetime.fromisoformat(first["finished_at"]), first["state"] in {"results", "empty"},
                               prices, {r["fare_key"] or r["itinerary"] for r in fresh},
                               repeated=not fresh and any(r["event"] == "repeat" for r in batch))
    return history


def leads(db, profile_id, profile, now):
    """Cached evidence can redirect existing live slots, never generate additional requests."""
    candidates = defaultdict(list)
    if not profile.search.optimization.verify_cached:
        return candidates
    since = (now - timedelta(hours=profile.search.freshness_hours)).isoformat()
    for row in db.execute("""
        SELECT o.id,o.data,q.data AS request
        FROM observation_sources s JOIN observations o ON s.observation=o.id
        JOIN attempts a ON a.id=o.attempt JOIN queries q ON q.id=a.query
        LEFT JOIN verifications v ON v.discovery=o.id
        WHERE s.mode='cached' AND s.event IN ('new','changed') AND q.profile=?
          AND a.state='results' AND v.discovery IS NULL AND o.retrieved_at>=? AND o.retrieved_at<?
          AND (s.expires_at IS NULL OR s.expires_at>?)
    """, (profile_id, since, now.isoformat(), now.isoformat())):
        offer = Offer.model_validate_json(row["data"])
        if assess(offer, profile).promising:
            q = Query.model_validate_json(row["request"]).model_copy(update={
                "day": offer.departure_day, "market": None, "through": None, "method": None, "direct": False,
            })
            candidates[q].append((row["id"], offer))
    return candidates


def compare_leads(store, candidates, attempt):
    for observation, initial in candidates:
        if attempt.result.outcome not in {"results", "empty"}:
            status = "request_error"
        else:
            evidence = [(similarity(initial, other), initial.base_price == other.base_price)
                        for other in attempt.result.offers if not other.indicative]
            status = ("corroborated" if ("same_itinerary", True) in evidence else
                      "uncertain" if any(match != "different" for match, _ in evidence) else "not_reproduced")
        store.verification(observation, attempt.id, stamp(), status,
                           "Independent route/date check; cached price remains indicative")


def save_decisions(db, job, strategy, selection, instant, shadow=0):
    # The v3 integer shadow key identifies the arm: 0=executed, 1=legacy
    # full-budget shadow, >=2=explicit daily budget across all profiles.
    def values(decision, position):
        q = decision.query
        reason = {"why": decision.reason, "features": decision.features, "coverage_warning": selection.warning}
        return (job["id"], strategy, int(shadow), instant.isoformat(), q.key(job["provider"], job["profile"]),
                q.model_dump_json(), position, decision.score, json.dumps(reason))
    db.executemany("INSERT INTO decisions VALUES (?,?,?,?,?,?,?,?,?)", [
        *(values(d, i) for i, d in enumerate(selection.chosen, 1)),
        *(values(d, None) for d in selection.postponed),
    ])


def balance(selection, progress):
    """Keep the full comprehensive set, spacing previously unanswered queries evenly."""
    answered, missing = [], []
    for decision in selection.chosen:
        prior = progress.get(decision.query)
        (answered if prior and prior.last_success else missing).append(decision)
    if not answered or not missing:
        return selection
    total = len(selection.chosen)
    slots = {i * total // len(missing) for i in range(len(missing))}
    old, new = iter(answered), iter(missing)
    return Selection([replace(next(new if i in slots else old), reason="comprehensive / spread coverage gaps")
                      for i in range(total)])


def schedule(store, job, entry, profile, origins, destinations, today, targets, variants):
    now = utcnow()
    mode = profile.search.optimization.strategy
    name = "current" if mode == "shadow" else mode
    provider, profile_id = job["provider"], job["profile"]
    context = Context(profile, now, profile.search.max_requests, limits=entry.limits,
                      cached=Capability.CACHED in entry.capabilities)
    context.progress = store.progress(profile_id, provider)
    context.offset = store.rotation_offset(job)
    trial = json.loads(job["snapshot"]).get("evaluation", {})
    shares = trial.get("shares", {})
    with store.connect() as db:
        candidates = leads(db, profile_id, profile, now) if Capability.LIVE in entry.capabilities else {}
        # A connectivity delay or service restart must not re-rank the day with
        # partial results, repeat an attempted lookup, or mint new shadow plans.
        existing = db.execute("""
            SELECT d.data, EXISTS (SELECT 1 FROM attempts a WHERE a.job=d.job AND a.query=d.query) AS attempted
            FROM decisions d WHERE d.job=? AND d.shadow=0 AND d.position IS NOT NULL ORDER BY d.position
        """, (job["id"],)).fetchall()
        if existing:
            return [Query.model_validate_json(r["data"]) for r in existing if not r["attempted"]], candidates, None
        context.signals = set(candidates)
        if mode != "current":
            if not shares:
                context.history = load_history(db, provider, profile_id, now)
            first = db.execute("SELECT min(started_at) FROM jobs WHERE profile=? AND provider=?",
                               (profile_id, provider)).fetchone()[0]
            context.first_seen = datetime.fromisoformat(first) if first else now
        for values in usage(db, provider, now, entry.limits).values():
            if values["remaining"] is not None:
                context.budget = min(context.budget, values["remaining"])
            if entry.limits.cost_micros:
                context.budget = min(context.budget, values["remaining_micros"] // entry.limits.cost_micros)

    def space():
        return iter(targets) if targets is not None else plan(profile, origins, destinations, today, variants)

    if targets is not None:
        chosen = Selection([Decision(q, "explicit target") for q in targets[:context.budget]])
    else:
        chosen = STRATEGIES[name].select(space(), context)
    if shares and trial.get("balance_coverage") and profile.search.mode == "comprehensive" and targets is None:
        chosen = balance(chosen, context.progress)
    shadows = {}
    if mode == "shadow":
        if shares:
            with store.connect() as db:
                for budget, slots in shares.items():
                    arm = int(budget)
                    history = load_history(db, provider, profile_id, now, arm=arm, start=trial["start_utc"])
                    shadow = replace(context, history=history, budget=slots,
                                     offset=sum(h.attempts for h in history.values()), progress={})
                    shadows[arm] = STRATEGIES["adaptive"].select(space(), shadow)
        else:
            shadows[1] = STRATEGIES["adaptive"].select(space(), context)
    with store.connect(write=True) as db:
        save_decisions(db, job, name, chosen, now)
        for arm, selection in shadows.items():
            save_decisions(db, job, "adaptive", selection, now, shadow=arm)
    warning = "Provider request or spending budget exhausted" if not context.budget else None
    if context.budget and context.budget < profile.search.max_requests and len(chosen.chosen) == context.budget:
        warning = "Plan capped by remaining provider request or spending budget"
    if not chosen.chosen and chosen.postponed and not warning:
        warning = chosen.postponed[0].reason
    return [d.query for d in chosen.chosen], candidates, warning
