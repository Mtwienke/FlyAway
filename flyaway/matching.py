"""Comparison keys never replace the original provider-specific itinerary or quote."""

from datetime import UTC

from .models import Offer, Query, digest


def physical_key(offer: Offer) -> str | None:
    """Prefer a complete operating designator, falling back to the marketed service."""
    trips = []
    for journey in (offer, *offer.onward):
        if not journey.segments or (journey.stops is not None and journey.stops != len(journey.segments) - 1):
            return None
        segments = []
        for s in journey.segments:
            carrier, number = s.operating_airline, s.operating_number
            if not (carrier and number):
                carrier, number = s.airline, s.flight_number
            if not (carrier and number and s.departure and s.arrival):
                return None
            times = [(t.astimezone(UTC) if t.tzinfo else t).isoformat() for t in (s.departure, s.arrival)]
            segments.append([s.origin, s.destination, carrier, number, *times])
        trips.append(segments)
    return digest(trips)


def similarity(left: Offer, right: Offer) -> str:
    if (left.origin, left.destination, left.departure_day) != (right.origin, right.destination, right.departure_day):
        return "different"
    a, b = physical_key(left), physical_key(right)
    if a and a == b:
        return "same_itinerary"
    if left.departure and right.departure:
        if left.departure.replace(tzinfo=None) != right.departure.replace(tzinfo=None):
            return "different"
    return "uncertain"


def fare_key(offer: Offer, provider: str, query: Query) -> str | None:
    """Price-independent, provider-specific product proxy. Never key by price/route alone."""
    trip = offer.identity(provider)
    if not trip and offer.indicative:
        # A partial cached record is comparable only as a quote, not as a physical flight.
        if offer.departure and offer.airlines and offer.metadata.get("flight_number"):
            trip = [offer.origin, offer.destination, offer.departure.isoformat(), offer.airlines,
                    offer.metadata["flight_number"], offer.duration_minutes, offer.stops,
                    [leg.model_dump(mode="json") for leg in offer.onward]]
        elif offer.provider_offer_id:
            trip = [offer.provider_offer_id, offer.origin, offer.destination, str(offer.departure_day)]
    if not trip:
        return None
    return digest([provider, trip, physical_key(offer), query.adults, query.children, query.infants,
                   offer.cabin or query.cabin, offer.fare_family, offer.booking_provider,
                   offer.baggage.model_dump(mode="json"), offer.self_transfer, offer.airport_change,
                   offer.metadata.get("fare_conditions")])


def quote_key(offer: Offer, fare: str) -> str:
    return digest([fare, offer.model_dump(mode="json", include={
        "base_price", "quoted_currency", "total_price", "taxes", "fees", "price_kind",
    })])


def record_source(db, observation, provider, query, offer, retrieved, *, historical=False):
    source = provider or "unknown"
    mode = "cached" if offer.indicative else "live"
    if historical and not offer.indicative and provider not in {"fast-flights", "fast-flights-playwright"}:
        mode = "unknown"
    fare = fare_key(offer, source, query)
    quote = quote_key(offer, fare) if fare else None
    observed_at = offer.observed_at.astimezone(UTC).isoformat() if offer.observed_at else None
    event, repeated = "new", None
    if offer.expires_at and offer.expires_at <= retrieved:
        event = "expired"
    elif fare:
        if mode == "cached":
            # Market A and B may alternate different prices for one product.
            # Comparing only to the last response would manufacture a change on every poll.
            previous = db.execute(
                "SELECT observation FROM observation_sources WHERE quote_key=? AND mode='cached' "
                "AND event IN ('new','changed') AND (expires_at IS NULL OR expires_at>?) "
                "AND (observed_at IS NULL OR ? IS NULL OR observed_at=?) ORDER BY observation DESC LIMIT 1",
                (quote, retrieved.isoformat(), observed_at, observed_at),
            ).fetchone()
            if previous:
                event, repeated = "repeat", previous[0]
        last = db.execute(
            "SELECT observation,quote_key FROM observation_sources WHERE fare_key=? "
            "AND event NOT IN ('expired','repeat') ORDER BY observation DESC LIMIT 1", (fare,),
        ).fetchone()
        if last and last[1] != quote and not repeated:
            event = "changed"
    db.execute(
        "INSERT INTO observation_sources VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (observation, source, mode, query.market, physical_key(offer), fare, quote, event, repeated,
         observed_at,
         offer.expires_at.astimezone(UTC).isoformat() if offer.expires_at else None),
    )
