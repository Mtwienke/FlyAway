"""Provider registrations carry capabilities, operator limits and independent usage policy."""

import os
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from enum import StrEnum
from typing import Callable

from .config import Configuration, Limits, Profile
from .models import Provider


def retry_after_seconds(header: str | None) -> int | None:
    if header:
        try:
            if header.isdecimal():
                return min(int(header), 31536000)
            return max(0, min(31536000, math.ceil((parsedate_to_datetime(header) - datetime.now(UTC)).total_seconds())))
        except (TypeError, ValueError, OverflowError):
            pass
    return None


class Permission(StrEnum):
    ALLOWED = "allowed"
    PROHIBITED = "prohibited"
    UNKNOWN = "unknown"


class Capability(StrEnum):
    LIVE = "LIVE_SEARCH"
    CACHED = "CACHED_SEARCH"
    MONTHLY = "MONTHLY_SEARCH"
    ROUND_TRIP = "ROUND_TRIP"
    VERIFICATION = "PRICE_VERIFICATION"
    IMPORT = "HISTORICAL_IMPORT"


@dataclass(frozen=True)
class Policy:
    background: Permission = Permission.UNKNOWN
    history: Permission = Permission.UNKNOWN
    redistribution: Permission = Permission.UNKNOWN
    raw: Permission = Permission.UNKNOWN
    attribution: str | None = None
    max_cache_seconds: int | None = None
    max_per_minute: int | None = None


@dataclass
class Registration:
    adapter: Provider
    capabilities: frozenset[Capability]
    policy: Policy = Policy()
    limits: Limits = field(default_factory=Limits)
    enabled: bool = True
    problem: str | None = None
    variants: Callable[[Profile], list[dict]] = lambda profile: [{}]
    legacy: bool = False

    @property
    def identifier(self):
        return self.adapter.identifier

    def validate(self, profile, scheduled):
        if not self.enabled or self.problem:
            raise ValueError(self.problem or "Provider disabled")
        if not self.capabilities.intersection({Capability.LIVE, Capability.CACHED}):
            raise ValueError("No matching search capability")
        if scheduled and self.policy.background != Permission.ALLOWED and not (
            self.legacy and self.policy.background == Permission.UNKNOWN
        ):
            raise ValueError("Background search permission not established")
        if self.policy.history != Permission.ALLOWED and not (
            self.legacy and self.policy.history == Permission.UNKNOWN
        ):
            raise ValueError("History storage permission not established")
        if profile.trip == "round-trip" and Capability.ROUND_TRIP not in self.capabilities:
            raise ValueError("Round trips unsupported")
        return self.variants(profile)


class Registry:
    def __init__(self):
        self.entries: dict[str, Registration] = {}

    def register(self, entry: Registration):
        if entry.identifier in self.entries:
            raise ValueError("Duplicate provider ID")
        policy, limits = entry.policy, entry.limits
        if policy.max_per_minute:
            limits.per_minute = min(limits.per_minute or policy.max_per_minute, policy.max_per_minute)
        if policy.max_cache_seconds is not None and limits.ttl_seconds > policy.max_cache_seconds:
            raise ValueError("Provider cache retention exceeded")
        self.entries[entry.identifier] = entry

    def supporting(self, capability: Capability):
        return [e for e in self.entries.values() if e.enabled and not e.problem and capability in e.capabilities]


def existing(adapter: Provider, limits: Limits | None = None):
    def variants(profile):
        if profile.children or profile.infants:
            raise ValueError("Existing transport supports adults only")
        return [{}]

    # Preserve the selected pre-existing transport and retention policy only. No
    # inference of broader permission for new adapters, fallbacks or extra calls.
    return Registration(adapter, frozenset({Capability.LIVE}), Policy(raw=Permission.ALLOWED),
                        limits or Limits(circuit_failures=0), variants=variants, legacy=True)


def build_registry(config: Configuration, default: Provider) -> Registry:
    from .aviasales import Aviasales

    registry = Registry()
    cfg = config.providers.get(default.identifier)
    primary = existing(default, cfg.limits if cfg else None)
    primary.enabled = cfg.enabled if cfg else True
    registry.register(primary)
    cfg = config.providers.get(Aviasales.identifier)
    adapter = Aviasales(os.environ.get("TRAVELPAYOUTS_API_TOKEN"), cfg.options if cfg else {})
    registry.register(adapter.registration(cfg))
    return registry
