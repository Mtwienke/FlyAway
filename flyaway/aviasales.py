"""Travelpayouts' cached Data API. Each search() makes at most one HTTP request."""

import json
import re
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from typing import Literal
from urllib.parse import parse_qs, urlsplit

import httpx
from pydantic import Field, model_validator

from .config import Limits, Settings
from .models import Journey, Offer, Outcome, Query, SearchResponse, Segment, parse_money
from .providers import Capability, Permission, Policy, Registration, retry_after_seconds

BASE = "https://api.travelpayouts.com/aviasales/v3/"
MARKETS = frozenset("ru ua by kz uz az ge tj kg am it fr pl us in tz md ro ke za at il gr es pt nl".split())


class Options(Settings):
    markets: list[str] = Field(default=["us"], min_length=1)
    method: Literal["prices_for_dates", "grouped_prices"] = "prices_for_dates"
    monthly: bool = False
    direct: bool = False
    limit: int = Field(30, ge=1, le=1000)
    pages: int = Field(1, ge=1, le=10)

    @model_validator(mode="after")
    def validate_markets(self):
        if len(set(self.markets)) != len(self.markets) or not set(self.markets) <= MARKETS:
            raise ValueError("Use distinct published Aviasales markets")
        if self.method == "grouped_prices" and self.pages != 1:
            raise ValueError("Grouped prices are not paginated")
        return self


def timestamp(value):
    if value in ("", None):
        return None
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("Missing UTC offset")
    return parsed


def number(row, field, minimum=0):
    value = row.get(field)
    if value is not None and (type(value) is not int or value < minimum):
        raise ValueError("Malformed numeric field")
    return value


def normalize(row, query, envelope_currency):
    if not isinstance(row, dict):
        raise ValueError("Expected fare")
    origin = row.get("origin_airport") or row["origin"]
    destination = row.get("destination_airport") or row["destination"]
    depart = timestamp(row["departure_at"])
    back = timestamp(row.get("return_at"))
    if not depart:
        raise ValueError("Missing departure")
    if (origin != query.origin or destination != query.destination
            or not query.day <= depart.date() <= (query.through or query.day)
            or (back.date() if back else None) != query.return_day):
        if query.through:
            return None  # Month search: exclude dates and airport pairs outside the profile.
        raise ValueError("Route or trip mismatch")
    currency = (row.get("currency") or envelope_currency or "").upper()
    if currency != query.currency or (envelope_currency and envelope_currency.upper() != currency):
        raise ValueError("Unconfirmed quote currency")
    price = parse_money(row["price"], currency)
    if not price or not price.minor:
        raise ValueError("Invalid price")
    carrier = row.get("airline")
    flight = row.get("flight_number")
    if carrier and not re.fullmatch(r"[A-Z0-9]{2,3}", carrier):
        raise ValueError("Invalid carrier")
    if flight is not None and not re.fullmatch(r"[0-9A-Z]{1,8}", str(flight)):
        raise ValueError("Invalid flight")
    stops = number(row, "transfers")
    if query.direct and stops != 0:
        raise ValueError("Nonstop not established")
    duration = number(row, "duration", 1)
    outbound = number(row, "duration_to") or (duration if not back else None)
    # A connecting quote's single designator cannot identify an entire journey.
    segments = [Segment(origin=origin, destination=destination, departure=depart, airline=carrier,
                        flight_number=str(flight) if flight is not None else None, minutes=outbound)] if stops == 0 else []
    onward = [Journey(origin=destination, destination=origin, departure=back,
                      stops=number(row, "return_transfers"), duration_minutes=number(row, "duration_back"))] if back else []
    link = row.get("link") or ""
    parsed = urlsplit(link)
    params = parse_qs(parsed.query)
    identifier = params.get("expected_price_uuid", [None])[0]
    if identifier and not re.fullmatch("[a-fA-F0-9-]{36}", identifier):
        identifier = None
    # No raw body or arbitrary upstream parameters. Keep only the reproducible search path.
    path = parsed.path if re.fullmatch(r"/search/[A-Za-z0-9_-]+", parsed.path) else None
    gate = row.get("gate")
    seller = gate if isinstance(gate, str) and re.fullmatch(r"[\w .-]{1,100}", gate) else None
    return Offer(
        provider_offer_id=identifier, origin=origin, destination=destination, departure_day=depart.date(),
        departure=depart, duration_minutes=duration, stops=stops, segments=segments, onward=onward,
        airlines=[carrier] if carrier else [], base_price=price, quoted_currency=currency,
        quoted_amount=str(row["price"]), price_kind="cached_search_fare", indicative=True,
        observed_at=timestamp(row.get("found_at")), expires_at=timestamp(row.get("expires_at")),
        search_url="https://www.aviasales.com" + path if path else None, booking_provider=seller,
        metadata={"flight_number": str(flight) if flight is not None else None,
                  "duration_to": outbound, "market": query.market, "method": query.method},
    )


class Aviasales:
    identifier = "aviasales"

    def __init__(self, token: str | None, options=None, *, transport=None):
        self._token = (token or "").strip()
        self.options = Options.model_validate(options or {})
        self.transport = transport

    def get_provider_capabilities(self):
        return {"version": "data-v3", "cached": True, "one_way": True, "round_trip": True,
                "market_selection": True, "pagination": self.options.method == "prices_for_dates",
                "markets": self.options.markets, "method": self.options.method, "source_window_hours": 48}

    def variants(self, profile):
        if (profile.adults, profile.children, profile.infants, profile.cabin) != (1, 0, 0, "economy"):
            raise ValueError("Cached indications only supported for one adult economy discovery")
        if profile.return_from and self.options.monthly:
            raise ValueError("Use exact pairs for flexible round trips")
        return [{"market": m, "direct": self.options.direct, "method": self.options.method,
                 "monthly": self.options.monthly} for m in self.options.markets]

    def registration(self, cfg):
        limits = Limits(per_second=1, per_minute=30, per_day=100, per_month=1000, max_concurrent=1,
                        min_refresh_seconds=21600, ttl_seconds=3600, timeout_seconds=15)
        if cfg:
            limits = Limits.model_validate({**limits.model_dump(), **cfg.limits.model_dump(exclude_unset=True)})
        return Registration(
            self, frozenset({Capability.CACHED, Capability.MONTHLY, Capability.ROUND_TRIP}),
            Policy(background=Permission.ALLOWED, history=Permission.ALLOWED, raw=Permission.PROHIBITED,
                   attribution="Aviasales · cached prices may change", max_per_minute=600),
            limits, bool(cfg and cfg.enabled), None if self._token else "Missing TRAVELPAYOUTS_API_TOKEN", self.variants,
        )

    def parameters(self, q: Query):
        if q.market not in self.options.markets or q.method != self.options.method or q.page > self.options.pages:
            raise ValueError("Invalid request scope")
        params = dict(origin=q.origin, destination=q.destination, market=q.market,
                      departure_at=q.day.strftime("%Y-%m") if q.through else str(q.day),
                      direct=str(q.direct).lower(), currency=q.currency.lower())
        if q.return_day:
            params["return_at"] = str(q.return_day)
        if q.method == "prices_for_dates":
            params.update(one_way=str(q.return_day is None).lower(), sorting="price",
                          unique="false", limit=self.options.limit, page=q.page)
        else:
            params.update(group_by="departure_at")
        return params

    def parse(self, body, q):
        try:
            envelope = json.loads(body, parse_float=Decimal)
            if not isinstance(envelope, dict) or envelope.get("success") is not True or envelope.get("error"):
                return SearchResponse([], Outcome.FAILED, error="Data API rejected request")
            rows = envelope["data"]
            if q.method == "grouped_prices" and isinstance(rows, dict):
                rows = list(rows.values())
            if not isinstance(rows, list):
                raise ValueError
            offers, malformed = [], 0
            for row in rows:
                try:
                    offer = normalize(row, q, envelope.get("currency"))
                    if offer:
                        offers.append(offer)
                except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
                    malformed += 1
            if malformed:
                return SearchResponse(offers, Outcome.INVALID, error=f"{malformed} invalid or unconfirmed cached fare(s)")
            more = q.method == "prices_for_dates" and len(rows) == self.options.limit and q.page < self.options.pages
            return SearchResponse(offers, Outcome.RESULTS if offers else Outcome.EMPTY,
                                  next_page=q.page + 1 if more else None)
        except (ValueError, KeyError, TypeError, OverflowError):
            return SearchResponse([], Outcome.INVALID, error="Malformed Data API response")

    async def search(self, query, timeout):
        if not self._token:
            return SearchResponse([], Outcome.FAILED, request_sent=False, error="Missing TRAVELPAYOUTS_API_TOKEN")
        try:
            params = self.parameters(query)
            async with httpx.AsyncClient(timeout=timeout, trust_env=False, follow_redirects=False,
                                         transport=self.transport) as client:
                response = await client.get(BASE + self.options.method, params=params, headers={
                    "X-Access-Token": self._token, "Accept-Encoding": "gzip, deflate",
                })
        except (ValueError, UnicodeError):
            return SearchResponse([], Outcome.INVALID, request_sent=False, error="Invalid Data API configuration")
        except httpx.RequestError:
            return SearchResponse([], Outcome.FAILED, request_sent=None, error="Data API transport failure", retryable=True)
        status = response.status_code
        if status != 200:
            return SearchResponse([], Outcome.BLOCKED if status in {401, 403, 429} else Outcome.FAILED,
                                  error=f"Data API HTTP {status}", retryable=status == 408 or status >= 500,
                                  retry_after=retry_after_seconds(response.headers.get("retry-after")))
        if self._token.encode() in response.content:
            return SearchResponse([], Outcome.INVALID, error="Rejected unsafe Data API response")
        def header(name):
            value = response.headers.get(name, "")
            return int(value) if value.isdecimal() and len(value) <= 10 else None
        return replace(self.parse(response.content, query),
                       rate_remaining=header("x-rate-limit-remaining"), rate_reset=header("x-rate-limit-reset"))
