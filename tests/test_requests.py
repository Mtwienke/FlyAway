import asyncio
import json
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from fastapi.testclient import TestClient

from flyaway.api import create_app
from flyaway.aviasales import Aviasales
from flyaway.config import Limits, ProviderConfig, load_config
from flyaway.models import Outcome, SearchResponse
from flyaway.providers import Registry, existing
from flyaway.requests import Deferred, usage
from flyaway.runner import Execution
from flyaway.store import Store, utcnow
from test_aviasales import payload, query, row
from test_flyaway import CONFIG, FixtureProvider


class Reservations(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = Store(self.root / "test.sqlite")
        self.cfg, airports = load_config(CONFIG)
        p = self.cfg.profiles["january-expansion"]
        p.origins.include, p.destinations.include = ["CAN"], ["MUC"]
        p.hub_origins, p.major_destinations = [], []
        p.date_from = p.date_through = utcnow().date() + timedelta(days=30)
        p.search.min_interval_seconds = 0
        self.p = p
        self.q = query(day=p.date_from)
        self.store.initialize(self.cfg, airports)

    def start(self, adapter="aviasales", variants=None):
        snapshot = dict(profile=self.p.model_dump(mode="json"), origins=["CAN"], destinations=["MUC"],
                        timezone="UTC", as_of=str(utcnow().date()), variants=variants or [{}])
        self.store.start_job("january-expansion", adapter, snapshot, "manual")
        return self.store.next_job()

    def finish(self, job, q, attempt, result):
        self.store.finish_attempt(job, q, attempt, "discovery", result, keep_raw=False, pause_seconds=None)

    def test_atomic_duplicate_and_quota_reservations_across_connections(self):
        job = self.start()
        limits = Limits(per_month=1, per_day=5)

        def reserve(q):
            try:
                return Store(self.store.path).begin_attempt(job, q, "discovery", limits)
            except Deferred as exc:
                return str(exc)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(reserve, [self.q, self.q]))
        self.assertIn("Identical request in flight", results)
        attempt, = [v for v in results if isinstance(v, int)]
        self.finish(job, self.q, attempt, SearchResponse([], Outcome.EMPTY))
        self.assertEqual(reserve(self.q.model_copy(update={"market": "ru"})), "Provider month request limit")
        with self.store.connect() as db:
            self.assertEqual(usage(db, "aviasales", utcnow(), limits)["month"]["remaining"], 0)

    def test_daily_spend_short_window_and_cache_survive_restart(self):
        job = self.start()
        limits = Limits(cost_micros=7, daily_micros=10, monthly_micros=100)
        attempt = self.store.begin_attempt(job, self.q, "discovery", limits)
        self.finish(job, self.q, attempt, SearchResponse([], Outcome.EMPTY))
        for cap, message in [(limits, "spending"), (Limits(per_day=1), "day request"),
                             (Limits(per_minute=1), "Rolling"), (Limits(ttl_seconds=60), "TTL")]:
            with self.assertRaisesRegex(Deferred, message):
                Store(self.store.path).begin_attempt(job, self.q, "discovery", cap)

    def test_multi_market_cache_price_events_and_expiry(self):
        job = self.start()
        api = Aviasales("placeholder")
        for market, price, expiry in [("us", 310, None), ("ru", 310, None), ("ru", 290, None),
                                      ("us", 270, "2001-01-01T01:00:00Z")]:
            q = self.q.model_copy(update={"market": market})
            r = api.parse(payload(row(departure_at=f"{q.day}T12:00:00+08:00", price=price, expires_at=expiry)), q)
            self.finish(job, q, self.store.begin_attempt(job, q, "discovery"), r)
        with self.store.connect() as db:
            events = list(db.execute("SELECT event,market,repeated_of FROM observation_sources ORDER BY observation"))
            self.assertEqual([r[0] for r in events], ["new", "repeat", "changed", "expired"])
            self.assertEqual(tuple(events[1]), ("repeat", "ru", 1))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM observations").fetchone()[0], 4)

    def test_pages_each_reserve_and_empty_page_stops(self):
        api = Aviasales("placeholder", {"pages": 3, "limit": 1}, transport=httpx.MockTransport(
            lambda req: httpx.Response(200, content=payload(row(departure_at=f"{self.q.day}T10:00:00Z"))
                                       if req.url.params["page"] == "1" else payload())))
        entry = api.registration(ProviderConfig(enabled=True, limits={"per_second": None}))
        job = self.start(variants=entry.variants(self.p))
        asyncio.run(Execution(self.store, job, entry, True).run())
        with self.store.connect() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT page FROM request_usage ORDER BY attempt")], [1, 2])
            self.assertIsNone(self.store.raw(1))

    def test_independent_provider_jobs_and_circuit_breaker(self):
        broken = FixtureProvider(TimeoutError("secret"))
        primary = existing(broken, Limits(circuit_failures=1))
        registry = Registry()
        registry.register(primary)
        cached = Aviasales("placeholder", transport=httpx.MockTransport(lambda req: httpx.Response(200, content=payload())))
        registry.register(cached.registration(ProviderConfig(enabled=True)))
        self.p.providers = ["mock", "aviasales"]
        (self.root / "airports.csv").write_bytes((CONFIG / "airports.csv").read_bytes())
        (self.root / "profiles.json").write_text(self.cfg.model_dump_json())
        with TestClient(create_app(self.root, self.store.path, broken, registry=registry)) as client:
            jobs = client.post("/jobs", json={"profile": "january-expansion", "source": "schedule"}).json()["jobs"]
            for entry in jobs:
                for _ in range(100):
                    report = client.get("/jobs/" + entry["id"] + "/result").json()
                    if not report.get("provisional"):
                        break
                    time.sleep(0.01)
                self.assertNotIn("secret", json.dumps(report))
            self.assertEqual(report["coverage"]["empty"], 1)
            status = client.get("/providers").json()
            self.assertEqual(status["mock"]["health"], "paused")
            self.assertEqual(status["aviasales"]["health"], "ok")
            self.assertEqual(status["aviasales"]["usage"]["day"]["requests"], 1)
