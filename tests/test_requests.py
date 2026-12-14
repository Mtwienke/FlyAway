import asyncio
import json
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from analytics.export import snapshot
from flyaway.api import create_app
from flyaway.aviasales import Aviasales
from flyaway.config import Limits, ProviderConfig, load_config
from flyaway.models import Outcome, SearchResponse
from flyaway.monitoring import consolidated
from flyaway.providers import Capability, Registry, existing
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

    def start(self, adapter="aviasales", variants=None, capabilities=()):
        snapshot = dict(profile=self.p.model_dump(mode="json"), origins=["CAN"], destinations=["MUC"],
                        timezone="UTC", as_of=str(utcnow().date()), variants=variants or [{}],
                        capabilities=capabilities)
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
                                      ("us", 270, "2001-01-01T01:00:00Z"), ("us", 310, None)]:
            q = self.q.model_copy(update={"market": market})
            r = api.parse(payload(row(departure_at=f"{q.day}T12:00:00+08:00", price=price, expires_at=expiry)), q)
            self.finish(job, q, self.store.begin_attempt(job, q, "discovery"), r)
        with self.store.connect() as db:
            events = list(db.execute("SELECT event,market,repeated_of FROM observation_sources ORDER BY observation"))
            self.assertEqual([r[0] for r in events], ["new", "repeat", "changed", "expired", "repeat"])
            self.assertEqual(tuple(events[1]), ("repeat", "ru", 1))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM observations").fetchone()[0], 5)

    def test_pages_each_reserve_and_empty_page_stops(self):
        def page(req):
            number = int(req.url.params["page"])
            body = payload(row(departure_at=f"{self.q.day}T10:00:00Z", price=300 + number)) if number < 3 else payload()
            return httpx.Response(200, content=body)

        api = Aviasales("placeholder", {"pages": 4, "limit": 1}, transport=httpx.MockTransport(page))
        entry = api.registration(ProviderConfig(enabled=True, limits={"per_second": None}))
        job = self.start(variants=entry.variants(self.p), capabilities=[Capability.CACHED])
        self.store.finish_job(job["id"], *asyncio.run(Execution(self.store, job, entry, True).run()))
        with self.store.connect() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT page FROM request_usage ORDER BY attempt")], [1, 2, 3])
            self.assertIsNone(self.store.raw(1))
        report = consolidated(self.store, [self.store.job(job["id"])])
        self.assertEqual(report["jobs"][0]["coverage"]["results"], 1)
        self.assertEqual([r["price_minor"] for r in report["offers"]["cached"]], [30100, 30200])
        self.assertIsNone(report["best_live_minor"])
        self.assertEqual([r["price_minor"] for r in snapshot(self.store.path)["cached"]], [30100])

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

    def test_example_config_missing_key_and_shadow_evidence_api(self):
        (self.root / "airports.csv").write_bytes((CONFIG / "airports.csv").read_bytes())
        example = json.loads((CONFIG.parent / "docs/profiles.example.json").read_text())
        p = example["profiles"]["cached-example"]
        p["date_from"] = p["date_through"] = str(self.q.day)
        (self.root / "profiles.json").write_text(json.dumps(example))
        with patch.dict("os.environ", TRAVELPAYOUTS_API_TOKEN=""):
            with TestClient(create_app(self.root, self.store.path)) as client:
                self.assertEqual(client.get("/health").status_code, 200)
                self.assertEqual(client.post("/jobs", json={}).status_code, 409)
        cfg = load_config(self.root)[0].providers["aviasales"]
        registry = Registry()
        def respond(req):
            return httpx.Response(200, content=payload(row(
                origin=req.url.params["origin"], destination=req.url.params["destination"],
                departure_at=f"{self.q.day}T12:00:00+08:00")))
        entry = Aviasales("placeholder", cfg.options, transport=httpx.MockTransport(respond)).registration(cfg)
        registry.register(entry)
        with TestClient(create_app(self.root, self.store.path, registry=registry)) as client:
            response = client.post("/jobs", json={"max_requests": 1, "source": "schedule"})
            path = "/jobs/" + response.json()["id"]
            for _ in range(100):
                result = client.get(path + "/result").json()
                if not result.get("provisional"):
                    break
                time.sleep(0.01)
            self.assertEqual(result["coverage"]["cached_events"], {"new": 1})
            self.assertEqual(result["alternatives"][0]["verification"], "INDICATIVE")
            self.assertEqual(result["coverage"]["planned"], 16)
            self.assertEqual(client.get(path + "/queries").json()["total"], 16)
            self.assertEqual(client.get(path + "/decisions").json()[0]["observed_min_minor"], 31010)
            shadow = client.get(path + "/decisions?shadow=true").json()
            self.assertEqual(sum(r["observed_in_run"] for r in shadow), 1)
            self.assertTrue(client.get("/schedule").json()["trigger"]["catch_up"])
