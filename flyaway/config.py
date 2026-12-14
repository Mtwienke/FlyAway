import csv
import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

CURRENCY_DIGITS = dict.fromkeys(("EUR", "USD", "GBP", "CNY", "HKD", "CAD", "AUD", "SGD", "CHF"), 2)
CURRENCY_DIGITS["JPY"] = 0
Code = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
MoneyAmount = Annotated[Decimal, Field(ge=0, le=1_000_000_000)]


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Airport(Settings):
    iata_code: Code
    ident: str
    name: str
    municipality: str
    iso_country: str
    type: str
    scheduled_service: Literal["yes", "no"]


class AirportSelection(Settings):
    countries: list[Annotated[str, Field(pattern=r"^[A-Z]{2}$")]] = []
    types: list[Literal["small_airport", "medium_airport", "large_airport"]] = [
        "small_airport", "medium_airport", "large_airport",
    ]
    include: list[Code] = []
    exclude: list[Code] = []

    def resolve(self, airports: dict[str, Airport]) -> list[str]:
        for code in set(self.include + self.exclude):
            if code not in airports:
                raise ValueError(f"{code}: unknown airport code in catalogue")
        for country in self.countries:
            if not any(a.iso_country == country for a in airports.values()):
                raise ValueError(f"{country}: country not in catalogue")
        chosen = set(self.include)
        chosen.update(
            code for code, airport in airports.items()
            if airport.iso_country in self.countries
            and airport.scheduled_service == "yes" and airport.type in self.types
        )
        return sorted(chosen.difference(self.exclude))


class BaggageRequirement(Settings):
    cabin_bags: int = Field(ge=0, le=3)
    checked_bags: int = Field(ge=0, le=3)
    checked_kg: int = Field(ge=0, le=50)

    @model_validator(mode="after")
    def validate_weight(self) -> "BaggageRequirement":
        if self.checked_kg and not self.checked_bags:
            raise ValueError("checked_kg requires a checked bag")
        return self


class Limits(Settings):
    per_second: int | None = Field(None, ge=1)
    per_minute: int | None = Field(None, ge=1)
    per_day: int | None = Field(None, ge=0)
    per_month: int | None = Field(None, ge=0)
    max_concurrent: int = Field(5, ge=1, le=5)
    timeout_seconds: float = Field(120, gt=0, le=120)
    retries: int = Field(3, ge=0, le=3)
    backoff_seconds: float = Field(0, ge=0)
    jitter_seconds: float = Field(1, ge=0)
    circuit_failures: int = Field(5, ge=0, le=100)
    cooldown_seconds: int = Field(300, ge=1)
    ttl_seconds: int = Field(0, ge=0)
    min_refresh_seconds: int = Field(0, ge=0)
    max_refresh_seconds: int = Field(259200, gt=0)
    # All spending in EUR millionths. Positive charges require explicit budgets.
    cost_micros: int = Field(0, ge=0)
    daily_micros: int = Field(0, ge=0)
    monthly_micros: int = Field(0, ge=0)

    @model_validator(mode="after")
    def check_refresh(self):
        if max(self.ttl_seconds, self.min_refresh_seconds) > self.max_refresh_seconds:
            raise ValueError("Cache and minimum refresh cannot exceed maximum refresh")
        return self


class ProviderConfig(Settings):
    enabled: bool = False
    limits: Limits = Field(default_factory=Limits)
    options: dict = {}


class Optimization(Settings):
    strategy: Literal["current", "uniform", "adaptive", "shadow"] = "current"
    seed: int = 17
    exploit: float = Field(0.60, ge=0, le=1)
    explore: float = Field(0.25, ge=0, le=1)
    weights: dict[str, Annotated[float, Field(ge=0, le=100)]] = {}
    verify_cached: bool = False
    expected_interval_hours: float = Field(24, gt=0, le=744)

    @model_validator(mode="after")
    def check_shares(self):
        if self.exploit + self.explore > 1:
            raise ValueError("Exploitation and exploration exceed budget")
        return self


class Preferences(Settings):
    max_stops: int | None = Field(None, ge=0)
    max_layover: int | None = Field(None, ge=0)
    min_connection: int | None = Field(None, ge=0)
    allow_self_transfer: bool = True
    allow_airport_change: bool = True
    exclude_airports: list[Code] = []
    preferred_departure_hours: list[Annotated[int, Field(ge=0, le=23)]] = []
    preferred_arrival_hours: list[Annotated[int, Field(ge=0, le=23)]] = []


class SearchSettings(Settings):
    mode: Literal["prioritized", "comprehensive"] = "prioritized"
    max_requests: int = Field(12, ge=1, le=200)
    max_seconds: int = Field(300, ge=1, le=3600)
    max_concurrent: int = Field(1, ge=1, le=5)
    min_interval_seconds: float = Field(8, ge=0, le=600)
    timeout_seconds: float = Field(20, ge=1, le=120)
    retry_limit: int = Field(1, ge=0, le=3)
    max_consecutive_failures: int = Field(0, ge=0, le=20)
    connectivity_retry_minutes: int = Field(0, ge=0, le=1440)
    backoff_seconds: float = Field(10, ge=2, le=600)
    restriction_pause_seconds: int = Field(86400, ge=3600, le=604800)
    rotation_every: int = Field(4, ge=2, le=20)
    max_rechecks: int = Field(1, ge=0, le=20)
    minimum_scheduled_interval_hours: int = Field(20, ge=0, le=744)
    freshness_hours: int = Field(6, ge=1, le=24)
    allow_overlap: bool = False
    optimization: Optimization = Field(default_factory=Optimization)


class Notifications(Settings):
    channel: Literal["local", "email"] = "local"
    email_from: str | None = None
    email_to: str | None = None
    summary_every_days: int = Field(1, ge=0, le=365)
    verified_alerts: bool = True
    material_price_change: MoneyAmount = Decimal("15.00")
    near_budget_extra: MoneyAmount = Decimal("35.00")
    max_report_offers: int = Field(5, ge=1, le=12)

    @model_validator(mode="after")
    def validate_email(self) -> "Notifications":
        if self.channel == "email" and any(
            not address or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", address)
            for address in (self.email_from, self.email_to)
        ):
            raise ValueError("email channel requires email_from and email_to")
        return self


class RelativeDates(Settings):
    from_days: int = Field(ge=0, le=730)
    through_days: int = Field(ge=0, le=730)

    def resolve(self, today):
        if not 0 <= self.through_days - self.from_days <= 365:
            raise ValueError("Relative date range must be chronological and at most 366 days")
        return {"date_from": today + timedelta(days=self.from_days),
                "date_through": today + timedelta(days=self.through_days)}


class Profile(Settings):
    description: str
    providers: list[str] = []
    trip: Literal["one-way", "round-trip"] = "one-way"
    return_from: date | None = None
    return_through: date | None = None
    children: int = Field(0, ge=0, le=8)
    infants: int = Field(0, ge=0, le=9)
    preferences: Preferences = Field(default_factory=Preferences)
    adults: int = Field(1, ge=1, le=9)
    cabin: Literal["economy", "premium-economy", "business", "first"] = "economy"
    currency: Code
    language: str = Field("en", pattern=r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8}){0,2}$")
    departure_timezone: str = "Asia/Shanghai"
    date_from: date
    date_through: date
    relative_dates: RelativeDates | None = None
    origins: AirportSelection
    destinations: AirportSelection
    preferred_origins: list[Code] = []
    nearby_origins: list[Code] = []
    hub_origins: list[Code] = []
    major_destinations: list[Code] = []
    positioning_costs: dict[Code, MoneyAmount] = {}
    budget: MoneyAmount
    max_duration_minutes: int = Field(ge=1, le=10080)
    baggage: BaggageRequirement
    search: SearchSettings = Field(default_factory=SearchSettings)
    notifications: Notifications = Field(default_factory=Notifications)

    @model_validator(mode="before")
    @classmethod
    def initialize_dates(cls, data):
        if not isinstance(data, dict) or data.get("relative_dates") is None:
            return data
        if "date_from" in data or "date_through" in data or data.get("trip", "one-way") != "one-way":
            raise ValueError("Use relative_dates instead of fixed dates for one-way profiles only")
        try:
            today = datetime.now(ZoneInfo(data.get("departure_timezone", "Asia/Shanghai"))).date()
        except (KeyError, ValueError, TypeError) as exc:
            raise ValueError("Unknown departure time zone") from exc
        return {**data, **RelativeDates.model_validate(data["relative_dates"]).resolve(today)}

    @model_serializer(mode="wrap")
    def serialize_dates(self, handler):
        data = handler(self)
        if self.relative_dates:
            data.pop("date_from", None)
            data.pop("date_through", None)
        else:
            data.pop("relative_dates", None)
        return data

    def resolved(self, instant: datetime):
        """Freeze the departure window once for this submission, including restarts and retries."""
        if not self.relative_dates:
            return self
        dates = self.relative_dates.resolve(instant.astimezone(ZoneInfo(self.departure_timezone)).date())
        return self.model_copy(update={**dates, "relative_dates": None})

    @model_validator(mode="after")
    def validate_profile(self) -> "Profile":
        if len(set(self.providers)) != len(self.providers):
            raise ValueError("Duplicate provider")
        if self.adults + self.children > 9 or self.infants > self.adults:
            raise ValueError("Invalid passenger mix")
        if self.trip == "round-trip":
            if not self.return_from or not self.return_through or not (
                self.date_from <= self.return_from <= self.return_through
                and self.date_through <= self.return_through
                and (self.return_through - self.return_from).days <= 365
            ):
                raise ValueError("Require a chronological return window")
        elif self.return_from or self.return_through:
            raise ValueError("Unexpected one-way return dates")
        if not 0 <= (self.date_through - self.date_from).days <= 365:
            raise ValueError("require chronological departure window of at most 366 days")
        try:
            ZoneInfo(self.departure_timezone)
        except (KeyError, ValueError) as error:
            raise ValueError(f"unknown IANA time zone {self.departure_timezone}") from error
        digits = CURRENCY_DIGITS.get(self.currency)
        if digits is None:
            raise ValueError(f"unsupported currency: {self.currency}")
        values = (
            self.budget, self.notifications.material_price_change,
            self.notifications.near_budget_extra, *self.positioning_costs.values(),
        )
        if any(amount.scaleb(digits) % 1 for amount in values):
            raise ValueError(f"too many fractional digits for {self.currency}")
        return self


class Schedule(Settings):
    cron: str = Field(pattern=r"^\S+( \S+){4}$")
    timezone: str
    catch_up: bool = False

    @property
    def daily_time(self) -> time | None:
        minute, hour, *days = self.cron.split()
        if days == ["*", "*", "*"] and minute.isdecimal() and hour.isdecimal():
            if int(minute) < 60 and int(hour) < 24:
                return time(hour=int(hour), minute=int(minute))
        return None

    @model_validator(mode="after")
    def validate_timezone(self) -> "Schedule":
        try:
            ZoneInfo(self.timezone)
        except (KeyError, ValueError) as error:
            raise ValueError(f"unknown IANA time zone {self.timezone}") from error
        if self.catch_up and self.daily_time is None:
            raise ValueError("catch_up requires a daily schedule with one hour and minute, such as '0 8 * * *'")
        return self


class Retention(Settings):
    raw_days: int = Field(14, ge=0, le=365)
    history_days: int = Field(365, ge=1, le=3650)


class Evaluation(Settings):
    start: date
    days: int = Field(ge=1, le=365)
    profiles: list[str] = Field(min_length=1)
    discovery_provider: str
    shadow_budgets: list[Annotated[int, Field(ge=2, le=10000)]] = Field(min_length=1, max_length=10)
    balance_coverage: bool = False

    @property
    def end(self) -> date:
        return self.start + timedelta(days=self.days - 1)

    def allocations(self, sizes: dict[str, int]) -> dict[str, dict[int, int]]:
        """Largest remainder per daily budget; a budget is shared, never multiplied by profiles."""
        shares = {name: {} for name in sizes}
        total = sum(sizes.values())
        for budget in self.shadow_budgets:
            products = {name: size * min(total, budget) for name, size in sizes.items()}
            for name in sizes:
                shares[name][budget] = products[name] // total if total else 0
            left = min(total, budget) - sum(s[budget] for s in shares.values())
            if left:
                for name in sorted(sizes, key=lambda n: -(products[n] % total))[:left]:
                    shares[name][budget] += 1
        return shares


class Configuration(Settings):
    default_profile: str
    default_schedule: Schedule
    retention: Retention = Field(default_factory=Retention)
    profiles: dict[str, Profile]
    providers: dict[str, ProviderConfig] = {}
    evaluation: Evaluation | None = None

    @model_validator(mode="after")
    def validate_evaluation(self):
        trial = self.evaluation
        if trial:
            if len(set(trial.profiles)) != len(trial.profiles) or not set(trial.profiles) <= self.profiles.keys():
                raise ValueError("Evaluation needs distinct configured profiles")
            if len(set(trial.shadow_budgets)) != len(trial.shadow_budgets):
                raise ValueError("Duplicate shadow budget")
            if len({self.profiles[name].currency for name in trial.profiles}) != 1:
                raise ValueError("Consolidated monitoring requires one currency")
            if not self.default_schedule.catch_up:
                raise ValueError("Evaluation requires a daily schedule with catch-up")
            channels = {self.profiles[p].notifications.channel for p in trial.profiles}
            if len(channels) != 1 or len({(n.email_from, n.email_to) for p in trial.profiles
                                         if (n := self.profiles[p].notifications).channel == "email"}) > 1:
                raise ValueError("Consolidated monitoring needs one shared delivery channel and recipient")
        return self


def load_config(directory: Path) -> tuple[Configuration, dict[str, Airport]]:
    config = Configuration.model_validate_json((directory / "profiles.json").read_text())
    with (directory / "airports.csv").open(newline="", encoding="utf-8") as file:
        airports: dict[str, Airport] = {}
        for row in csv.DictReader(file):
            airport = Airport.model_validate(row)
            if airport.iata_code in airports:
                raise ValueError(f"duplicate catalogue code {airport.iata_code}")
            airports[airport.iata_code] = airport
    if config.default_profile not in config.profiles:
        raise ValueError("default_profile is not configured")
    for name, profile in config.profiles.items():
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", name) or name == "default":
            raise ValueError(f"invalid profile name: {name}")
        origins, destinations = profile.origins.resolve(airports), profile.destinations.resolve(airports)
        if not origins or not destinations or set(origins).intersection(destinations):
            raise ValueError(f"{name}: require nonempty, disjoint departure and arrival selections")
        priorities = set(profile.preferred_origins + profile.nearby_origins + profile.hub_origins)
        if not priorities.union(profile.positioning_costs) <= set(origins):
            raise ValueError(f"{name}: prioritized/positioning airport outside departure selection")
        if not set(profile.major_destinations) <= set(destinations):
            raise ValueError(f"{name}: major airport outside arrival selection")
    return config, airports
