"""Network-free providers for the real FlyAway worker. Only mounted in compose.demo.yaml."""

import json
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from flyaway.api import create_app
from flyaway.aviasales import Aviasales
from flyaway.config import Limits
from flyaway.connectivity import Connectivity
from flyaway.matching import record_source
from flyaway.models import Money, Offer, Outcome, Query, SearchResponse, Segment
from flyaway.providers import Capability, Permission, Policy, Registration, Registry, existing
from flyaway.store import Store, utcnow

ZONE = ZoneInfo("Asia/Shanghai")
CONFIG = Path("/tmp/demo-config")
DATABASE = Path("/data/scenarios.sqlite")
SCENARIOS = (
    "normal",
    "opportunity",
    "cached",
    "offline",
    "unavailable",
    "quota",
    "partial",
    "drop",
    "failed",
    "delivery-failure",
)
ROUTES = {"core": ["XIY", "CGO", "TFU"], "expansion": ["PEK", "PVG", "CAN", "HKG"]}
DESTINATIONS = ["FRA", "MUC", "DUS", "BER"]


def configuration(today):
    start = (today + timedelta(days=60)).replace(day=7)
    profiles = {
        name: {
            "description": "Simulated exchange student · " + name,
            "date_from": str(start),
            "date_through": str(start + timedelta(days=8)),
            "origins": {"include": origins},
            "destinations": {"include": DESTINATIONS},
            "currency": "EUR",
            "max_duration_minutes": 2400,
            "budget": "350.00",
            "baggage": {"cabin_bags": 1, "checked_bags": 1, "checked_kg": 20},
            "search": {
                "mode": "comprehensive",
                "min_interval_seconds": 0,
                "max_concurrent": 2,
                "max_requests": len(origins) * 36,
                "max_rechecks": 0,
                "retry_limit": 0,
                "connectivity_retry_minutes": 15,
                "max_consecutive_failures": 4,
            },
            "notifications": {
                "channel": "email",
                "email_from": "monitor@flyaway.test",
                "email_to": "student@flyaway.test",
            },
        }
        for name, origins in ROUTES.items()
    }
    return {
        "default_profile": "core",
        "profiles": profiles,
        "default_schedule": {"cron": "0 0 * * *", "timezone": str(ZONE), "catch_up": True},
        "evaluation": {
            "profiles": list(profiles),
            "start": str(today),
            "days": 28,
            "discovery_provider": "demo-cache",
            "shadow_budgets": [25, 50, 100, 150],
            "balance_coverage": True,
        },
    }


def fare(q, price=None):
    index = sum(map(ord, q.origin + q.destination)) + q.day.day
    departure = datetime.combine(q.day, time(9, 20), ZONE)
    minutes = 760 + index % 20 * 10
    arrival = departure + timedelta(minutes=minutes)
    segment = Segment(
        origin=q.origin,
        destination=q.destination,
        departure=departure,
        arrival=arrival,
        airline="ZZ",
        flight_number=str(index),
        minutes=minutes,
    )
    amount = price if price is not None else 425 + (index * 17) % 187
    return Offer(
        origin=q.origin,
        destination=q.destination,
        departure_day=q.day,
        departure=departure,
        arrival=arrival,
        duration_minutes=minutes,
        stops=0,
        segments=[segment],
        airlines=["ZZ"],
        base_price=Money(currency="EUR", minor=amount * 100),
        metadata={"synthetic": True},
    )


class DemoStore(Store):
    def defer_connection(self, job, seconds, reason, elapsed):
        return super().defer_connection(job, 4, reason, elapsed)


class Live:
    identifier = "demo-live"

    def get_provider_capabilities(self):
        return {"version": "fixture-v1", "synthetic": True}

    async def check_connectivity(self):
        if self.offline:
            self.offline = False
            return Connectivity(status="offline", reason="Simulated outage · 15 minutes compressed to 4 seconds")
        return Connectivity(status="online")

    async def search(self, query, timeout):
        if self.scenario == "failed" or (self.scenario == "partial" and query.origin == "CGO"):
            return SearchResponse([], Outcome.INVALID, error="Simulated invalid response")
        price = None
        if (query.origin, query.destination, query.day.day) == ("CAN", "MUC", 14):
            price = 340 if self.scenario == "opportunity" else 430
        if self.scenario == "drop" and (query.origin, query.destination, query.day.day) == ("XIY", "FRA", 10):
            price = 365
        if (query.origin, query.destination, query.day.day) == ("XIY", "MUC", 7):
            return SearchResponse([], Outcome.EMPTY)
        return SearchResponse([fare(query, price)], Outcome.RESULTS)


class Cache:
    identifier = "demo-cache"

    def __init__(self):
        # Use the real parser with synthetic envelopes. No HTTP transport is registered.
        self.parser = Aviasales(None, {"markets": ["ru", "us"], "monthly": True})

    def get_provider_capabilities(self):
        return {"version": "fixture-v1", "synthetic": True}

    async def search(self, q, timeout):
        if self.scenario == "failed":
            return SearchResponse([], Outcome.FAILED, error="Simulated cache error")
        day = q.day.replace(day=14)
        price = 320 if self.scenario == "cached" and q.origin == "CAN" else 410
        row = {
            "origin": q.origin,
            "destination": q.destination,
            "airline": "ZZ",
            "flight_number": "540",
            "duration": 800,
            "transfers": 1,
            "price": price + (6 if q.market == "us" else 0),
            "departure_at": f"{day}T09:20:00+08:00",
        }
        return self.parser.parse(json.dumps({"success": True, "currency": "eur", "data": [row]}), q)


def seed(db, config):
    """Insert a small synthetic history atomically, on a fresh demo volume only."""
    for ago in range(21, 0, -1):
        when = utcnow() - timedelta(days=ago)
        timestamp = when.isoformat()
        for profile, origins in ROUTES.items():
            spec = config.profiles[profile]
            key = f"synthetic-{profile}-{ago}"
            snapshot = {
                "profile": spec.model_dump(mode="json"),
                "origins": origins,
                "destinations": DESTINATIONS,
                "as_of": str(when.date()),
                "timezone": str(ZONE),
                "simulation": "history",
            }
            db.execute(
                "INSERT INTO jobs VALUES (?,?,?,'completed','manual',?,?,?,?,NULL,NULL)",
                (key, profile, Live.identifier, json.dumps(snapshot), timestamp, timestamp, timestamp),
            )
            for origin in origins:
                for destination in DESTINATIONS:
                    for offset in range(9):
                        day = spec.date_from + timedelta(days=offset)
                        q = Query(
                            origin=origin,
                            destination=destination,
                            day=day,
                            adults=1,
                            cabin="economy",
                            currency="EUR",
                            language="en",
                        )
                        query_key = q.key(Live.identifier, profile)
                        price = fare(q).base_price.minor // 100
                        if (origin, destination, day.day) == ("CAN", "MUC", 14):
                            price = 430
                        offer = fare(q, price + ((offset + ago * 7) % 23 - 11))
                        db.execute(
                            "INSERT INTO queries VALUES (?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                            "last_attempt=excluded.last_attempt,last_success=excluded.last_success,"
                            "last_price=excluded.last_price",
                            (
                                query_key,
                                profile,
                                Live.identifier,
                                q.model_dump_json(),
                                timestamp,
                                timestamp,
                                offer.base_price.minor,
                            ),
                        )
                        aid = db.execute(
                            "INSERT INTO attempts VALUES(NULL,?,?,'discovery',?,?,'results',1,NULL,NULL)",
                            (key, query_key, timestamp, timestamp),
                        ).lastrowid
                        db.execute(
                            "INSERT INTO request_usage VALUES(?,?,?,?,1,0,NULL,NULL)",
                            (aid, Live.identifier, q.key(Live.identifier, ""), timestamp),
                        )
                        itinerary = offer.identity(Live.identifier)
                        db.execute(
                            "INSERT OR IGNORE INTO itineraries VALUES(?,?,1,?,?)",
                            (itinerary, Live.identifier, offer.model_dump_json(), timestamp),
                        )
                        oid = db.execute(
                            "INSERT INTO observations(itinerary,attempt,retrieved_at,base_minor,currency,data,"
                            "verification_status) VALUES(?,?,?,?,'EUR',?,'PARTIALLY_VERIFIED')",
                            (itinerary, aid, timestamp, offer.base_price.minor, offer.model_dump_json()),
                        ).lastrowid
                        db.execute("INSERT INTO baggage VALUES (?,?)", (oid, offer.baggage.model_dump_json()))
                        record_source(db, oid, Live.identifier, q, offer, when)


class Demo:
    def __init__(self, path):
        self.store = DemoStore(path)
        self.live, self.cache = Live(), Cache()
        self.registry = Registry()
        self.registry.register(existing(self.live))
        self.registry.register(
            Registration(
                self.cache,
                frozenset({Capability.CACHED, Capability.MONTHLY}),
                Policy(background=Permission.ALLOWED, history=Permission.ALLOWED, raw=Permission.PROHIBITED),
                Limits(circuit_failures=0),
                variants=self.cache.parser.variants,
            )
        )

    def initialize(self, config):
        with self.store.connect(write=True) as db:
            if not db.execute("SELECT 1 FROM jobs LIMIT 1").fetchone():
                seed(db, config)
        self.select(None)

    def select(self, scenario):
        with self.store.connect() as db:
            running = db.execute("SELECT snapshot FROM jobs WHERE state IN ('queued','running') LIMIT 1").fetchone()
            if scenario == "duplicate":
                last = db.execute(
                    "SELECT snapshot FROM jobs WHERE source='schedule' ORDER BY rowid DESC LIMIT 1"
                ).fetchone()
                if not last:
                    raise HTTPException(409, "Run a scenario before testing duplicate suppression")
                scenario = json.loads(last[0])["simulation"]
        if running:
            active = json.loads(running[0])["simulation"]
            if scenario and scenario != active:
                raise HTTPException(409, "Finish the current demo first")
            if getattr(self.live, "scenario", None) == active:
                return active
            scenario = active
        scenario = scenario or "opportunity"
        if scenario not in SCENARIOS:
            raise HTTPException(422, "Unknown demo scenario")
        self.live.scenario = self.cache.scenario = scenario
        self.live.offline = scenario == "offline"
        cache = self.registry.entries[self.cache.identifier]
        cache.problem = "Simulated provider outage" if scenario == "unavailable" else None
        cache.limits.per_day = 0 if scenario == "quota" else None
        return scenario

    @staticmethod
    def configure_delivery(jobs, settings):
        if json.loads(jobs[0]["snapshot"])["simulation"] == "delivery-failure":
            settings["email_to"] = "invalid-recipient"


def server():
    CONFIG.mkdir(exist_ok=True)
    (CONFIG / "airports.csv").write_bytes(Path("/catalogue.csv").read_bytes())
    (CONFIG / "profiles.json").write_text(json.dumps(configuration(datetime.now(ZONE).date())))
    demo = Demo(DATABASE)
    return create_app(
        CONFIG, DATABASE, demo.live, registry=demo.registry, demo=demo, analytics_path=Path("/snapshot/fares.json")
    )
