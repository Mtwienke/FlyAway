import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Protocol

from pydantic import BaseModel, Field

from .config import CURRENCY_DIGITS


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class Money(BaseModel):
    minor: int = Field(ge=0, le=100_000_000_000)
    currency: str

    def text(self) -> str:
        digits = CURRENCY_DIGITS[self.currency]
        return f"{Decimal(self.minor).scaleb(-digits):.{digits}f} {self.currency}"


def parse_money(value: int | str | Decimal | None, currency: str | None) -> Money | None:
    """Only unambiguous decimal amounts with a supported, known currency."""
    if currency not in CURRENCY_DIGITS or value is None or isinstance(value, (bool, float)):
        return None
    try:
        amount = Decimal(value)
        scaled = amount.scaleb(CURRENCY_DIGITS[currency])
        if not scaled.is_finite() or not 0 <= scaled <= 100_000_000_000 or scaled % 1:
            return None
        return Money(minor=int(scaled), currency=currency)
    except (InvalidOperation, OverflowError, TypeError, ValueError):
        return None


class Query(BaseModel, frozen=True):
    origin: str
    destination: str
    day: date
    adults: int
    cabin: str
    currency: str
    language: str

    def key(self, provider: str, profile: str) -> str:
        return digest([provider, profile, self.model_dump(mode="json")])


class Segment(BaseModel):
    origin: str
    destination: str
    departure: datetime | None = None
    arrival: datetime | None = None
    airline: str | None = None
    flight_number: str | None = None
    minutes: int | None = None


class Layover(BaseModel):
    arrival_airport: str
    departure_airport: str
    minutes: int | None = None


class FieldState(StrEnum):
    UNKNOWN = "unknown"
    UNAVAILABLE = "unavailable"
    CONFIRMED = "confirmed"


class Baggage(BaseModel):
    cabin_state: FieldState = FieldState.UNKNOWN
    checked_state: FieldState = FieldState.UNKNOWN
    cabin_bags: int | None = None
    checked_bags: int | None = None
    checked_kg_per_bag: int | None = None
    extra_cost: Money | None = None
    evidence: str | None = None


class Offer(BaseModel):
    provider_offer_id: str | None = None
    origin: str
    destination: str
    departure_day: date
    departure: datetime | None = None
    arrival: datetime | None = None
    duration_minutes: int | None = None
    stops: int | None = None
    airlines: list[str] = Field(default_factory=list)
    segments: list[Segment] = Field(default_factory=list)
    layovers: list[Layover] = Field(default_factory=list)
    base_price: Money | None = None
    price_kind: str = "displayed_search_fare"
    quoted_amount: str | None = None
    quoted_currency: str | None = None
    baggage: Baggage = Field(default_factory=Baggage)
    total_price: Money | None = None
    booking_provider: str | None = None
    booking_url: str | None = None
    search_url: str | None = None
    indicative: bool = False

    def identity(self, provider: str) -> str | None:
        """Do not combine ambiguous rows across observations."""
        if not self.segments or not all(
            segment.departure is not None and segment.arrival is not None
            and segment.flight_number and segment.airline for segment in self.segments
        ):
            return None
        return digest([provider, [
            [s.origin, s.destination, s.departure.isoformat(), s.arrival.isoformat(), s.airline, s.flight_number]
            for s in self.segments
        ]])


class Outcome(StrEnum):
    RESULTS = "results"
    EMPTY = "empty"
    FAILED = "failed"
    BLOCKED = "blocked"
    INVALID = "invalid"
    INTERRUPTED = "interrupted"


class Verification(StrEnum):
    VERIFIED = "VERIFIED"
    PARTIALLY_VERIFIED = "PARTIALLY_VERIFIED"
    INDICATIVE = "INDICATIVE"
    UNVERIFIED = "UNVERIFIED"


@dataclass(frozen=True)
class SearchResponse:
    offers: list[Offer]
    outcome: Outcome
    raw: bytes | None = None
    error: str | None = None
    request_sent: bool | None = True
    retryable: bool = False
    retry_after: int | None = None


class Provider(Protocol):
    identifier: str

    def get_provider_capabilities(self) -> dict[str, object]: ...

    def generate_search_link(self, query: Query) -> str: ...

    async def search(self, query: Query, timeout: float) -> SearchResponse: ...
