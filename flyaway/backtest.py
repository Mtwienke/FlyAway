"""Chronological, partial-feedback replay. No provider, network or writable database required."""

import argparse
import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .audit import readonly
from .matching import fare_key
from .models import Offer, Query, digest
from .report import job_scope, job_targets
from .scheduling import STRATEGIES, Context, History
from .search import Progress, assess, plan


@dataclass
class Sample:
    at: datetime
    valid: bool
    transmitted: bool | None
    products: set[str] = field(default_factory=set)
    prices: dict[str, int] = field(default_factory=dict)
    relevant: set[str] = field(default_factory=set)
    totals: dict[str, int] = field(default_factory=dict)
    cached: bool = False


def samples(db, job, profile):
    """A slot represents the first actual discovery attempt, never a later retry or recheck."""
    data = {}
    for row in db.execute("""
        SELECT a.id,a.finished_at,a.state,a.request_sent,q.data
        FROM attempts a JOIN queries q ON q.id=a.query
        WHERE a.job=? AND a.kind='discovery' ORDER BY a.started_at,a.id
    """, (job["id"],)):
        q = Query.model_validate_json(row["data"])
        if q in data or not row["finished_at"]:
            continue
        sample = Sample(datetime.fromisoformat(row["finished_at"]), row["state"] in {"empty", "results"},
                        row["request_sent"])
        data[q] = sample
        if not sample.valid:
            continue
        for obs in db.execute("SELECT id,data FROM observations WHERE attempt=?", (row["id"],)):
            offer = Offer.model_validate_json(obs["data"])
            if offer.expires_at and offer.expires_at <= sample.at:
                continue
            sample.cached |= offer.indicative
            product = fare_key(offer, job["provider"], q) or f"ambiguous:{obs['id']}"
            sample.products.add(product)
            price = offer.comparable_price(profile.currency)
            if not price or not offer.duration_minutes:
                continue
            if offer.duration_minutes > profile.max_duration_minutes:
                continue
            sample.prices[product] = min(sample.prices.get(product, price.minor), price.minor)
            assessment = assess(offer, profile)
            if not assessment.failed and assessment.base_below_budget:
                sample.relevant.add(product)
                if not assessment.unknown and offer.total_price and not offer.indicative:
                    sample.totals[product] = offer.total_price.minor
    return data


@dataclass
class Replay:
    name: str
    history: dict[Query, History] = field(default_factory=dict)
    progress: dict[Query, Progress] = field(default_factory=dict)
    pending: list = field(default_factory=list)
    decisions: list = field(default_factory=list)
    slots: int = 0
    overlap: int = 0
    valid: int = 0
    sent: int = 0
    products: set = field(default_factory=set)
    relevant: set = field(default_factory=set)
    qualifying: set = field(default_factory=set)
    routes: set = field(default_factory=set)
    best: int | None = None
    total: int | None = None
    first_relevant: datetime | None = None
    first_qualifying: datetime | None = None
    first_reduction: datetime | None = None
    seen_cached: set = field(default_factory=set)

    def reveal(self, before=None):
        remaining = []
        for q, sample in sorted(self.pending, key=lambda pair: pair[1].at):
            if before and sample.at >= before:
                remaining.append((q, sample))
                continue
            self.overlap += 1
            self.sent += sample.transmitted == 1
            h = self.history.setdefault(q, History())
            keys = set(sample.prices.items())
            repeated = sample.cached and bool(keys) and keys <= self.seen_cached
            if sample.cached:
                self.seen_cached.update(keys)
            cheapest = min(sample.prices.values(), default=None)
            if cheapest is not None and h.prices and cheapest < h.prices[-1]:
                self.first_reduction = self.first_reduction or sample.at
            h.observe(sample.at, sample.valid, list(sample.prices.values()), sample.products, repeated=repeated)
            old = self.progress.get(q, Progress())
            if not sample.valid:
                continue
            self.valid += 1
            self.progress[q] = Progress(old.last_attempt, sample.at.isoformat(), cheapest)
            self.products.update(sample.products)
            self.routes.add((q.origin, q.destination))
            self.relevant.update(sample.relevant)
            self.qualifying.update(sample.totals)
            if cheapest is not None:
                self.best = min(self.best, cheapest) if self.best is not None else cheapest
            if sample.relevant:
                self.first_relevant = self.first_relevant or sample.at
            for value in sample.totals.values():
                self.first_qualifying = self.first_qualifying or sample.at
                self.total = min(self.total, value) if self.total is not None else value
        self.pending = remaining

    def decide(self, profile, when, space, budget, cached, cost):
        self.reveal(when)
        context = Context(profile, when, budget, self.history, self.slots, cached=cached, progress=self.progress)
        context.first_seen = datetime.fromisoformat(self.decisions[0]["time"]) if self.decisions else when
        context.limits.cost_micros = cost
        chosen = [d.query for d in STRATEGIES[self.name].select(space(), context).chosen]
        self.decisions.append({"time": when.isoformat(), "slots": len(chosen),
                               "selection_sha256": digest([q.model_dump(mode="json") for q in chosen])})
        self.slots += len(chosen)
        # A simulated decision is known, including when counterfactual outcomes are absent.
        for q in chosen:
            old = self.progress.get(q, Progress())
            self.progress[q] = Progress(when.isoformat(), old.last_success, old.last_price)
            self.history.setdefault(q, History()).attempted = when
        return chosen

    def metrics(self, start, oracle, cost):
        self.reveal()

        def seconds(at):
            return (at - start).total_seconds() if at else None
        return {
            "simulated_slots": self.slots, "overlap": self.overlap, "unknown_outcomes": self.slots - self.overlap,
            "logged_sent_in_overlap": self.sent, "valid_responses": self.valid, "estimated_micros": self.slots * cost,
            "unique_products": len(self.products), "relevant_displayed": len(self.relevant),
            "qualifying_known_totals": len(self.qualifying), "best_displayed_minor": self.best,
            "best_known_total_minor": self.total, "first_displayed_seconds": seconds(self.first_relevant),
            "first_qualifying_seconds": seconds(self.first_qualifying),
            "first_route_minimum_reduction_seconds": seconds(self.first_reduction),
            "routes_with_valid_response": len(self.routes), "observable_missed_displayed": len(oracle.relevant - self.relevant),
            "observable_missed_known_totals": len(oracle.qualifying - self.qualifying) if oracle.qualifying else None,
            "observable_regret_minor": self.best - oracle.best if self.best is not None and oracle.best is not None else None,
            "unique_per_100_slots": round(100 * len(self.products) / self.slots, 2) if self.slots else None,
            "decisions": self.decisions,
        }


def replay(db, profile_id, provider, budget, seed=17, cost=0):
    if budget < 1 or cost < 0:
        raise ValueError("Require positive slot budget and non-negative cost")
    runs = [Replay(name) for name in ("current", "uniform", "adaptive")]
    oracle = Replay("logged")
    start = currency = None
    for job in db.execute("""
        SELECT * FROM jobs WHERE profile=? AND provider=? AND started_at IS NOT NULL
        ORDER BY started_at,id
    """, (profile_id, provider)):
        snapshot = json.loads(job["snapshot"])
        if "retry_of" in snapshot or job_targets(job) is not None:
            continue
        profile, origins, destinations, today = job_scope(job)
        when = datetime.fromisoformat(job["started_at"])
        start = start or when
        if currency and currency != profile.currency:
            raise ValueError("Split currency changes into separate experiments")
        currency = profile.currency
        profile.search.optimization.seed = seed
        variants = snapshot.get("variants") or [{}]

        def space():
            return plan(profile, origins, destinations, today, variants)

        choices = [run.decide(profile, when, space, min(budget, profile.search.max_requests),
                              any(v.get("market") for v in variants), cost) for run in runs]
        # No outcome from this epoch has been read by a policy before all decisions are final.
        observed = samples(db, job, profile)
        for run, selected in zip(runs, choices):
            run.pending.extend((q, observed[q]) for q in selected if q in observed)
        oracle.pending.extend(observed.items())
    if not start:
        raise ValueError("No matching ordinary jobs; targeted and retry jobs are excluded")
    oracle.reveal()
    return {
        "profile": profile_id, "provider": provider, "currency": currency, "seed": seed, "budget_per_epoch": budget,
        "epochs": len(runs[0].decisions), "observable_samples": oracle.overlap,
        "observable_best_minor": oracle.best, "observable_displayed_products": len(oracle.relevant),
        "scope": "Simulated first discovery slots only. Unknown outcomes are not failures. Logged overlap is partial.",
        "strategies": {run.name: run.metrics(start, oracle, cost) for run in runs},
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--provider", default="fast-flights-playwright")
    parser.add_argument("--budget", type=int, default=36)
    parser.add_argument("--seed", type=int, default=17)
    parser.add_argument("--cost-micros", type=int, default=0)
    args = parser.parse_args()
    with readonly(args.database) as db:
        print(json.dumps(replay(db, args.profile, args.provider, args.budget, args.seed, args.cost_micros), indent=2))
