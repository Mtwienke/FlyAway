from bisect import insort
from dataclasses import dataclass
from datetime import date, timedelta
from calendar import monthrange
from heapq import nsmallest
from itertools import product
from operator import itemgetter
from typing import Iterable, Iterator

from .config import Profile
from .matching import physical_key
from .models import FieldState, Offer, Outcome, Query, Verification, parse_money


@dataclass(frozen=True)
class Progress:
    last_attempt: str | None = None
    last_success: str | None = None
    last_price: int | None = None


def departure_days(profile: Profile, today: date) -> list[date]:
    start = max(today, profile.date_from)
    return [start + timedelta(days=n) for n in range((profile.date_through - start).days + 1)]


def windows(profile: Profile, today: date, monthly=False):
    day = max(today, profile.date_from)
    while day <= profile.date_through:
        through = min(profile.date_through, day.replace(day=monthrange(day.year, day.month)[1])) if monthly else day
        if profile.return_from:
            back = max(profile.return_from, day)
            while back <= profile.return_through:
                yield day, None, back
                back += timedelta(days=1)
        else:
            yield day, through if monthly else None, None
        day = through + timedelta(days=1)


def plan(profile: Profile, origins: list[str], destinations: list[str], today: date, variants=None) -> Iterator[Query]:
    variants = variants or [{}]
    for variant in variants:
        options = dict(variant)
        monthly = options.pop("monthly", False)
        for origin, destination, dates in product(origins, destinations, windows(profile, today, monthly)):
            day, through, back = dates
            yield Query(
                origin=origin, destination=destination, day=day, through=through, return_day=back,
                adults=profile.adults, children=profile.children, infants=profile.infants,
                cabin=profile.cabin, currency=profile.currency, language=profile.language, **options,
            )


def order_queries(
    queries: Iterable[Query], profile: Profile, progress: dict[Query, Progress], rotation_offset: int, limit: int,
) -> list[Query]:
    major_ranks = {code: index for index, code in enumerate(profile.major_destinations)}

    def history(query: Query) -> Progress:
        return progress.get(query, Progress())

    def recent_key(query: Query):
        state = history(query)
        return (state.last_attempt or "", state.last_success or "", query.day, query.origin, query.destination)

    def band_for(query: Query) -> int:
        preferred = query.origin in profile.preferred_origins
        nearby = query.origin in profile.nearby_origins
        major = query.destination in profile.major_destinations
        return (
            0 if preferred and major else 1 if preferred or (nearby and major)
            else 2 if query.origin in profile.hub_origins or nearby else 3
        )

    def priority_key(query: Query):
        state = history(query)
        major_order = major_ranks.get(query.destination, len(major_ranks))
        return (
            state.last_attempt is not None, state.last_price is None, state.last_price or 0,
            major_order == len(major_ranks), query.day, major_order,
            state.last_attempt or "", query.origin, query.destination,
        )

    if profile.search.mode == "comprehensive":
        def comprehensive_key(query: Query):
            state = history(query)
            return (
                state.last_attempt or "", state.last_success or "", band_for(query), query.day,
                major_ranks.get(query.destination, len(major_ranks)), query.origin, query.destination,
            )

        return nsmallest(limit, queries, key=comprehensive_key)

    def retain(queue: list[tuple], key: tuple, query: Query) -> None:
        if len(queue) < limit or key < queue[-1][0]:
            insort(queue, (key, query), key=itemgetter(0))
            if len(queue) > limit:
                queue.pop()

    oldest_ranked: list[tuple] = []
    bands: list[list[tuple]] = [[], [], [], []]
    available = 0
    for query in queries:
        retain(oldest_ranked, recent_key(query), query)
        retain(bands[band_for(query)], priority_key(query), query)
        available += 1
    oldest = map(itemgetter(1), oldest_ranked)
    remaining = [map(itemgetter(1), band) for band in bands]
    cycle = (0, 0, 1, 0, 1, 2, 0, 2)
    selected: set[Query] = set()
    ordered = []
    for index in range(min(limit, available)):
        slot = rotation_offset + index
        query = None
        if (slot + 1) % profile.search.rotation_every:
            favored = cycle[(slot - slot // profile.search.rotation_every) % len(cycle)]
            for band in (favored, *(other for other in range(len(bands)) if other != favored)):
                query = next((candidate for candidate in remaining[band] if candidate not in selected), None)
                if query is not None:
                    break
        if query is None:
            query = next(candidate for candidate in oldest if candidate not in selected)
        selected.add(query)
        ordered.append(query)
    return ordered


@dataclass
class Assessment:
    failed: list[str]
    unknown: list[str]
    base_below_budget: bool
    promising: bool
    verification: Verification


def assess(
    offer: Offer, profile: Profile, *, recheck: str | None = None, recent: bool = True,
    result_state: str = Outcome.RESULTS,
) -> Assessment:
    failed, unknown = [], []
    budget = parse_money(profile.budget, profile.currency).minor
    near_budget = budget + parse_money(profile.notifications.near_budget_extra, profile.currency).minor
    base = offer.comparable_price(profile.currency)
    total = offer.total_price if offer.total_price and offer.total_price.currency == profile.currency else None
    if base is None:
        unknown.append("displayed price in configured currency")
    elif base.minor > budget:
        failed.append("displayed price exceeds budget")
    if total is None:
        unknown.append("total price including required baggage / checkout")
    elif total.minor > budget:
        failed.append("total price exceeds budget")
    if offer.duration_minutes is None:
        unknown.append("total itinerary duration")
    elif offer.duration_minutes > profile.max_duration_minutes:
        failed.append("itinerary exceeds duration limit")
    if offer.departure is None or offer.arrival is None:
        unknown.append("scheduled departure or arrival time")
    if not offer.identity(""):
        unknown.append("complete segment identifiers for itinerary recheck")
    if profile.trip == "round-trip" and not offer.onward:
        unknown.append("return journey")
    if offer.cabin and offer.cabin != profile.cabin:
        failed.append("wrong cabin")
    if offer.indicative and not offer.cabin:
        unknown.append("cabin class")
    prefs = profile.preferences
    for leg in (offer, *offer.onward):
        airports = {leg.origin, leg.destination}
        for segment in leg.segments:
            airports.update((segment.origin, segment.destination))
        if airports.intersection(prefs.exclude_airports):
            failed.append("excluded airport")
        elif prefs.exclude_airports and not leg.segments and leg.stops != 0:
            unknown.append("connection airports")
        if prefs.max_stops is not None:
            if leg.stops is None:
                unknown.append("stop count")
            elif leg.stops > prefs.max_stops:
                failed.append("too many stops")
        if prefs.min_connection is not None or prefs.max_layover is not None:
            if leg.stops is None or leg.stops > len(leg.layovers):
                unknown.append("connection times")
            for stop in leg.layovers:
                if stop.minutes is None:
                    unknown.append("connection time")
                elif prefs.max_layover is not None and stop.minutes > prefs.max_layover:
                    failed.append("layover too long")
                elif prefs.min_connection is not None and stop.minutes < prefs.min_connection:
                    failed.append("connection too short")
    change = offer.airport_change
    if any(s.arrival_airport != s.departure_airport for leg in (offer, *offer.onward) for s in leg.layovers):
        change = True
    for allow, actual, label in [(prefs.allow_airport_change, change, "airport change"),
                                 (prefs.allow_self_transfer, offer.self_transfer, "self-transfer")]:
        if not allow and actual is not False:
            (failed if actual else unknown).append(label)
    bag = offer.baggage
    for required, state, count, label in [
        (profile.baggage.cabin_bags, bag.cabin_state, bag.cabin_bags, "cabin baggage"),
        (profile.baggage.checked_bags, bag.checked_state, bag.checked_bags, "checked baggage"),
    ]:
        if not required:
            continue
        if state == FieldState.UNAVAILABLE or state == FieldState.CONFIRMED and count is not None and count < required:
            failed.append(f"required {label} unavailable")
        elif state != FieldState.CONFIRMED or count is None:
            weight = f" of at least {profile.baggage.checked_kg} kg per bag" if (
                label == "checked baggage" and profile.baggage.checked_kg
            ) else ""
            unknown.append(f"{required} {label} item(s){weight}")
        elif label == "checked baggage" and profile.baggage.checked_kg:
            if bag.checked_kg_per_bag is None:
                unknown.append(f"checked allowance of at least {profile.baggage.checked_kg} kg per bag")
            elif bag.checked_kg_per_bag < profile.baggage.checked_kg:
                failed.append(f"checked allowance below {profile.baggage.checked_kg} kg per bag")

    if offer.indicative or not recent:
        status = Verification.INDICATIVE
    elif result_state != Outcome.RESULTS:
        status = Verification.UNVERIFIED
        unknown.append("provider returned a partial or invalid result")
    elif recheck == "not_reproduced":
        status = Verification.UNVERIFIED
        unknown.append("same itinerary and quote could not be reproduced")
    elif recheck == "matched" and not failed and not unknown:
        status = Verification.VERIFIED
    elif offer.identity("") and offer.departure and offer.arrival and base is not None:
        status = Verification.PARTIALLY_VERIFIED
    else:
        status = Verification.UNVERIFIED
    plausible = bool(base and base.minor <= near_budget and unknown and not any(
        reason != "displayed price exceeds budget" for reason in failed
    ))
    return Assessment(failed, unknown, base is not None and base.minor <= budget, plausible, status)


def matches(initial: Offer, followup: Offer, provider: str) -> bool:
    identity = initial.identity(provider)
    return bool(
        identity and identity == followup.identity(provider)
        and physical_key(initial) is not None and physical_key(initial) == physical_key(followup)
        and not initial.indicative and not followup.indicative
        and initial.departure == followup.departure and initial.arrival == followup.arrival
        and initial.base_price is not None and initial.base_price == followup.base_price
        and initial.duration_minutes is not None and initial.duration_minutes == followup.duration_minutes
        and initial.baggage == followup.baggage and initial.total_price == followup.total_price
        and initial.booking_provider == followup.booking_provider
        and initial.cabin == followup.cabin and initial.fare_family == followup.fare_family
        and initial.self_transfer == followup.self_transfer and initial.airport_change == followup.airport_change
        and initial.fees == followup.fees and initial.taxes == followup.taxes
        and initial.onward == followup.onward
        and initial.metadata.get("fare_conditions") == followup.metadata.get("fare_conditions")
    )
