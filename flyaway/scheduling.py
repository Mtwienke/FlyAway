"""Pure search policies shared by production, shadow planning and chronological replay."""

import math
import random
from dataclasses import dataclass, field
from datetime import datetime
from statistics import median
from typing import Iterable, Protocol
from zoneinfo import ZoneInfo

from .config import Limits, Profile
from .models import Query, parse_money
from .search import Progress, order_queries


@dataclass
class History:
    attempted: datetime | None = None
    succeeded: datetime | None = None
    attempts: int = 0
    successes: int = 0
    covered: int = 0
    repeats: int = 0
    prices: list[int] = field(default_factory=list)
    last_offers: set[str] = field(default_factory=set)
    novelty: float = 0

    def observe(self, at, valid, prices, offers, *, repeated=False):
        self.attempted = at
        self.attempts += 1
        if not valid:
            return
        self.succeeded = at
        self.successes += 1
        self.covered += bool(offers or repeated)
        self.repeats = self.repeats + 1 if repeated else 0
        if repeated:
            return
        self.novelty = len(offers - self.last_offers) / max(1, len(offers))
        self.last_offers = offers
        if prices:
            self.prices = self.prices[-19:] + [min(prices)]


@dataclass
class Context:
    profile: Profile
    now: datetime
    budget: int
    history: dict[Query, History] = field(default_factory=dict)
    offset: int = 0
    limits: Limits = field(default_factory=Limits)
    cached: bool = False
    signals: set[Query] = field(default_factory=set)
    progress: dict[Query, Progress] = field(default_factory=dict)
    first_seen: datetime | None = None


@dataclass(frozen=True)
class Decision:
    query: Query
    reason: str
    score: float | None = None
    features: dict = field(default_factory=dict)


@dataclass
class Selection:
    chosen: list[Decision]
    postponed: list[Decision] = field(default_factory=list)
    warning: str | None = None


class Strategy(Protocol):
    def select(self, candidates: Iterable[Query], context: Context) -> Selection: ...


class Current:
    def select(self, candidates, context):
        if not context.budget:
            return Selection([])
        ordered = order_queries(candidates, context.profile, context.progress, context.offset, context.budget)
        return Selection([Decision(q, context.profile.search.mode) for q in ordered])


def age(now, then):
    return max(0, (now - then).total_seconds()) if then else math.inf


WEIGHTS = {
    "price": 3, "target": 2, "volatility": 1, "change": 1, "novelty": 1,
    "staleness": 1, "uncertainty": 1, "urgency": 1, "reliability": 1, "coverage": 1,
    "information": 1, "affordability": 1, "cached_lead": 4,
}


def features(q, history, context, target, today):
    prices = history.prices
    center = median(prices) if prices else None
    deviation = median(abs(v - center) for v in prices) if prices else 0
    delta = abs(prices[-1] - prices[-2]) if len(prices) >= 2 else 0
    span = ((q.through or q.day) - q.day).days + 1
    return {
        "price": target / (target + center) if center is not None else 0.5,
        "target": min(1, target / max(1, prices[-1])) if prices else 0.5,
        "volatility": deviation / (deviation + target / 10),
        "change": delta / (delta + target / 10),
        "novelty": history.novelty,
        "staleness": min(1, age(context.now, history.succeeded) / context.limits.max_refresh_seconds),
        "uncertainty": 1 / math.sqrt(1 + len(prices)),
        "urgency": 7 / (7 + max(0, (q.day - today).days)),
        "reliability": (1 + history.successes) / (2 + history.attempts),
        "coverage": (1 + history.covered) / (2 + history.successes),
        "information": (span / (span + 1)) / (1 + history.repeats),
        "affordability": 1000 / (1000 + context.limits.cost_micros),
        "cached_lead": int(q in context.signals),
    }


def allocations(options, size, offset):
    """Weighted fair sequence. Tiny runs still get exploration and coverage over time."""
    shares = (options.exploit, options.explore, max(0, 1 - options.exploit - options.explore))
    used = [0, 0, 0]
    # Bounded deterministic cycle, independent of Python's process-randomized hash.
    start = offset % 100
    for i in range(start + size):
        lane = max(range(3), key=lambda k: (i + 1) * shares[k] - used[k])
        used[lane] += 1
        if i >= start:
            yield lane


class Rotation:
    def __init__(self, *, adaptive=False):
        self.adaptive = adaptive

    def select(self, candidates, context):
        limits = context.limits
        options = context.profile.search.optimization
        rng = random.Random(options.seed + context.offset)
        target = max(1, parse_money(context.profile.budget, context.profile.currency).minor)
        weights = {**WEIGHTS, **options.weights}
        if weights.keys() != WEIGHTS.keys() or not sum(weights.values()):
            raise ValueError("Invalid heuristic weights")
        wait = limits.max_refresh_seconds
        today = context.now.astimezone(ZoneInfo(context.profile.departure_timezone)).date()
        ranked, postponed = [], []
        total = 0
        for q in candidates:
            total += 1
            h = context.history.get(q) or History()
            elapsed = age(context.now, h.attempted)
            refresh = limits.min_refresh_seconds
            if self.adaptive and context.cached and h.repeats:
                refresh = min(wait, max(refresh, limits.ttl_seconds, 60) * 2 ** min(h.repeats, 6))
            if elapsed < refresh or age(context.now, h.succeeded) < limits.ttl_seconds:
                if len(postponed) < 500:
                    postponed.append(Decision(q, "refresh/TTL hold" if not h.repeats else "unchanged cached fare hold"))
                continue
            values = features(q, h, context, target, today) if self.adaptive else {}
            score = sum(weights[k] * v for k, v in values.items()) / sum(weights.values())
            since = h.attempted or context.first_seen or context.now
            ranked.append((q, elapsed, score, rng.random(), h.attempts, age(context.now, since)))
        oldest = sorted(ranked, key=lambda x: (-x[1], x[3]))
        due = sorted(ranked, key=lambda x: (-x[5], x[3]))
        overdue = sum(row[5] >= wait for row in due)
        # Earliest deadline first: reserve slots now if a prefix could not fit
        # into the remaining runs before its deadline. Don't spend the entire
        # budget trying to catch up an impossible backlog.
        interval = options.expected_interval_hours * 3600
        capacity = context.budget * max(1, int(wait // interval))
        required = max((i - max(0, int((wait - row[5]) // interval)) * context.budget
                        for i, row in enumerate(due, 1)), default=0)
        reserve = max(overdue, required) if capacity >= total else overdue
        lanes = (
            iter(sorted(ranked, key=lambda x: (-x[2], x[3]))),
            iter(sorted(ranked, key=lambda x: (x[4], x[3]))),
            iter(oldest),
        )
        chosen, selected = [], set()

        def explain(row, reason):
            q = row[0]
            values = features(q, context.history.get(q) or History(), context, target, today) if self.adaptive else {}
            return Decision(q, reason, round(row[2], 6) if values else None,
                            {k: round(v, 4) for k, v in values.items()})

        for i, lane in enumerate(allocations(options, min(context.budget, len(ranked)), context.offset)):
            if not self.adaptive:
                lane = 2
            if self.adaptive and i < reserve:
                row, reason = due[i], "maximum wait" if i < overdue else "coverage deadline"
            else:
                row = next(item for item in lanes[lane] if item[0] not in selected)
                reason = ("exploit", "explore", "coverage")[lane]
            chosen.append(explain(row, reason))
            selected.add(row[0])
        for row in ranked:
            if len(postponed) >= 500:
                break
            if row[0] not in selected:
                postponed.append(explain(row, "outside allocated slots"))
        warning = None
        if required > context.budget or capacity < total or wait < interval:
            warning = (f"Coverage at risk: {overdue} overdue, {total} candidates, "
                       f"{context.budget} slots/run, at most {capacity} slots per maximum wait at configured cadence")
        return Selection(chosen, postponed, warning)


STRATEGIES: dict[str, Strategy] = {"current": Current(), "uniform": Rotation(), "adaptive": Rotation(adaptive=True)}
