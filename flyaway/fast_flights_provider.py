import asyncio
import base64
import binascii
import json
import re
from datetime import UTC, datetime
from decimal import Decimal
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode, urlsplit

from fast_flights import FlightQuery, Passengers, create_query
from fast_flights.querying import Query as FastQuery
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory
from google.protobuf.message import DecodeError
from primp import AsyncClient
from selectolax.lexbor import LexborHTMLParser

from .models import Layover, Offer, Outcome, Query, SearchResponse, Segment, parse_money

SEARCH_URL = "https://www.google.com/travel/flights/search"


def _price_token_type():
    # Field numbers observed in the public ds:1 response sample in upstream issue #101.
    # Unknown fields are ignored. Failure to decode leaves the fare currency unknown.
    file = descriptor_pb2.FileDescriptorProto(name="flyaway_price_token.proto", package="flyaway")
    money = file.message_type.add(name="QuotedMoney")
    money.field.add(name="currency", number=3, type=descriptor_pb2.FieldDescriptorProto.TYPE_STRING)
    token = file.message_type.add(name="PriceToken")
    token.field.add(
        name="money", number=3, type=descriptor_pb2.FieldDescriptorProto.TYPE_MESSAGE,
        type_name=".flyaway.QuotedMoney",
    )
    pool = descriptor_pool.DescriptorPool()
    pool.Add(file)
    return message_factory.GetMessageClass(pool.FindMessageTypeByName("flyaway.PriceToken"))


PriceToken = _price_token_type()


def quoted_currency(token: str | None) -> str | None:
    if not isinstance(token, str):
        return None
    try:
        raw = base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True)
        code = PriceToken.FromString(raw).money.currency
        return code if re.fullmatch(r"[A-Z]{3}", code) else None
    except (binascii.Error, DecodeError):
        return None


def _number(value: object) -> int | None:
    return value if type(value) is int and value > 0 else None


def _local(day: list | None, clock: list | None) -> datetime | None:
    # Zero components may be omitted, including [] for 00:00; null is unknown.
    if day is None or clock is None or len(clock) > 2:
        return None
    hours, minutes = (clock + [None, None])[:2]
    return datetime(*day, hours or 0, minutes or 0)


def _slot(row: list, index: int):
    return row[index] if len(row) > index else None


def _segment(row: list) -> Segment:
    carrier = _slot(row, 22) or []
    number = _slot(carrier, 1)
    return Segment(
        origin=row[3], destination=row[6],
        departure=_local(_slot(row, 20), _slot(row, 8)),
        arrival=_local(_slot(row, 21), _slot(row, 10)),
        airline=_slot(carrier, 0), flight_number=str(number) if number is not None else None,
        minutes=_number(_slot(row, 11)),
    )


def _offer(row: list, query: Query, url: str) -> Offer:
    itinerary, price = row[0], row[1] or []
    segments = [_segment(segment) for segment in itinerary[2]]
    origin, destination = itinerary[3], itinerary[6]
    departure = _local(itinerary[4], itinerary[5])
    if (
        not segments or origin != query.origin or destination != query.destination
        or segments[0].origin != origin or segments[-1].destination != destination
        or (departure is not None and departure.date() != query.day)
        or (segments[0].departure is not None and segments[0].departure.date() != query.day)
        or (departure is not None and segments[0].departure is not None and departure != segments[0].departure)
    ):
        raise ValueError("itinerary does not confirm the requested route/date")
    arrival = _local(_slot(itinerary, 7), _slot(itinerary, 8))
    money_row = _slot(price, 0) or []
    amount = _slot(money_row, 1)
    offer_token = _slot(price, 1)
    currency = quoted_currency(offer_token)
    return Offer(
        provider_offer_id=offer_token if isinstance(offer_token, str) else None,
        origin=origin, destination=destination, departure_day=query.day, departure=departure,
        arrival=arrival, duration_minutes=_number(_slot(itinerary, 9)), stops=len(segments) - 1,
        airlines=itinerary[1] or [], segments=segments,
        layovers=[
            Layover(arrival_airport=item[1], departure_airport=item[2], minutes=_number(item[0]))
            for item in (_slot(itinerary, 13) or [])
        ],
        base_price=parse_money(amount, currency), quoted_amount=str(amount) if amount is not None else None,
        quoted_currency=currency, search_url=url,
    )


def parse_response(raw: bytes, query: Query, url: str) -> SearchResponse:
    """Parse both Fast Flights result blocks, retaining partial rows without claiming coverage."""
    html = LexborHTMLParser(raw)
    script = html.css_first(r"script.ds\:1")
    if script is None:
        title = html.css_first("title")
        title_text = (title.text() if title else "").lower()
        if (
            html.css_first("form#captcha-form, iframe[src*='recaptcha']") is not None
            or any(marker in title_text for marker in ("before you continue", "unusual traffic", "access denied"))
        ):
            return SearchResponse([], Outcome.BLOCKED, raw, "Google returned an access/consent page")
        return SearchResponse([], Outcome.INVALID, raw, "Google Flights data script missing")

    script_text = script.text()
    if re.search(r"\berrorHasStatus\s*:\s*true\s*[,}]", script_text):
        error_code = re.search(r"\bdata\s*:\s*\[\s*(\d+)\s*,", script_text)
        detail = f" (code {error_code[1]})" if error_code else ""
        return SearchResponse([], Outcome.FAILED, raw, f"Google Flights returned an error payload{detail}")

    try:
        payload = json.loads(script_text.split("data:", 1)[1].rsplit(",", 1)[0], parse_float=Decimal)
        blocks = [payload[2], payload[3]]
        if not all(block is None or (isinstance(block, list) and block) for block in blocks):
            raise ValueError("unexpected result blocks")
        groups = [block[0] for block in blocks if block is not None]
        if not any(isinstance(group, list) for group in groups) or any(
            group is not None and not isinstance(group, list) for group in groups
        ):
            raise ValueError("no identifiable set of results or explicit empty list")
    except (IndexError, KeyError, TypeError, ValueError):
        return SearchResponse([], Outcome.INVALID, raw, "Unrecognized Fast Flights result data")

    offers = []
    invalid_rows = 0
    for group in groups:
        for item in group or []:
            try:
                offers.append(_offer(item, query, url))
            except (IndexError, KeyError, TypeError, ValueError):
                invalid_rows += 1
    if invalid_rows:
        return SearchResponse(offers, Outcome.INVALID, raw, f"{invalid_rows} malformed or mismatched itinerary row(s)")
    return SearchResponse(offers, Outcome.RESULTS if offers else Outcome.EMPTY, raw)


def retry_after_seconds(header: str | None) -> int | None:
    if header:
        if header.isdecimal():
            return min(int(header), 31536000)
        try:
            return max(0, min(31536000, int((parsedate_to_datetime(header) - datetime.now(UTC)).total_seconds())))
        except (TypeError, ValueError, OverflowError):
            pass
    return None


class FastFlights:
    identifier = "fast-flights"

    def get_provider_capabilities(self) -> dict[str, object]:
        return {
            "version": "3.1.0", "one_way": True, "grouped_airports": False, "flexible_dates": False,
            "currency_selection": True, "language_selection": True, "point_of_sale_selection": False,
            "segments": True, "local_times": True, "time_zones": False, "airline_names": True,
            "flight_numbers": "best effort from raw results", "total_duration": "best effort from raw results",
            "baggage_count_quote_filter": True, "fare_specific_baggage": False, "baggage_pricing": False,
            "checkout_verification": False, "booking_url": False, "search_url": True,
            "pagination": False, "provider_result_limit": "opaque",
        }

    def build_query(self, query: Query) -> FastQuery:
        # Keep quotes unfiltered; price and duration must also be available for alternatives.
        return create_query(
            flights=[FlightQuery(str(query.day), query.origin, query.destination)],
            trip="one-way", seat=query.cabin, passengers=Passengers(adults=query.adults),
            currency=query.currency, language=query.language,
        )

    def generate_search_link(self, query: Query) -> str:
        return f"{SEARCH_URL}?{urlencode(self.build_query(query).params())}"

    async def search(self, query: Query, timeout: float) -> SearchResponse:
        url = self.generate_search_link(query)
        # Match the pinned provider's normal transport and make HTTP outcome visible.
        # Never follow consent/challenge redirects or modify cookies.
        client = AsyncClient(
            impersonate="chrome_145", impersonate_os="macos", timeout=timeout, follow_redirects=False,
        )
        try:
            async with asyncio.timeout(timeout):
                response = await client.get(url)
        except Exception as error:
            # Do not log full URLs, proxies or response bodies.
            return SearchResponse(
                [], Outcome.FAILED, error=f"Transport failure ({type(error).__name__})",
                request_sent=None, retryable=True,
            )
        status = response.status_code
        raw = response.content
        redirect = urlsplit(response.headers.get("location") or "")
        if status in {401, 403, 429, 451} or (
            300 <= status < 400 and (
                redirect.hostname == "consent.google.com" or redirect.path.startswith(("/sorry", "/travel/flights/unsupported"))
            )
        ):
            reason = " (Google consent redirect)" if redirect.hostname == "consent.google.com" else ""
            return SearchResponse(
                [], Outcome.BLOCKED, raw, f"HTTP {status}{reason}",
                retry_after=retry_after_seconds(response.headers.get("retry-after")),
            )
        if status != 200:
            return SearchResponse([], Outcome.FAILED, raw, f"HTTP {status}", retryable=status == 408 or status >= 500)
        return parse_response(raw, query, url)
