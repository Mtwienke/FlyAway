import json
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from analytics.export import publish
from flyaway.api import create_app
from flyaway.aviasales import Aviasales
from flyaway.config import load_config
from flyaway.connectivity import Connectivity
from flyaway.models import Outcome, SearchResponse
from flyaway.planning import load_history
from flyaway.providers import Registry, existing
from flyaway.store import Store
from test_aviasales import payload, row
from test_flyaway import CONFIG, FixtureProvider, sample

ONLINE = Connectivity(status="online")
OFFLINE = Connectivity(status="offline", reason="No Google connection")


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.database = self.root / "monitor.sqlite"
        self.store = Store(self.database)
        self.config, _ = load_config(CONFIG)
        self.zone = ZoneInfo(self.config.default_schedule.timezone)
        self.now = datetime.now(self.zone).replace(hour=8, minute=0, second=0, microsecond=0)
        start = time.monotonic()

        def clock():
            return self.now.astimezone(UTC) + timedelta(seconds=time.monotonic() - start)

        self.clock = clock
        for module in ("api", "store", "planning", "monitoring", "runner"):
            self.enterContext(patch(f"flyaway.{module}.utcnow", side_effect=clock))
        self.config.evaluation.start = self.now.date()
        self.day = (self.now.date() + timedelta(days=80)).replace(day=7)
        for name in self.config.evaluation.profiles:
            p = self.config.profiles[name]
            p.date_from = self.day
            p.date_through = self.day + timedelta(days=8)
            p.search.min_interval_seconds = 0
        (self.root / "airports.csv").write_bytes((CONFIG / "airports.csv").read_bytes())
        self.live = FixtureProvider()
        self.live.check_connectivity = AsyncMock(return_value=ONLINE)
        self.live.search = AsyncMock(return_value=SearchResponse([], Outcome.EMPTY))
        cfg = self.config.providers["aviasales"]
        self.cached = Aviasales("fixture", cfg.options)
        self.cached.search = AsyncMock(return_value=SearchResponse([], Outcome.EMPTY))
        self.registry = Registry()
        self.registry.register(existing(self.live))
        cache = self.cached.registration(cfg)
        cache.limits.per_minute = cache.limits.per_second = None
        self.registry.register(cache)

    def client(self, analytics_path=None):
        (self.root / "profiles.json").write_text(self.config.model_dump_json())
        return TestClient(create_app(self.root, self.database, self.live, registry=self.registry,
                                     analytics_path=analytics_path))

    def submit(self, client, source="schedule"):
        response = client.post("/monitor", json={"source": source})
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()

    def report(self, client, batch, *, delayed=False):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            report = client.get(batch["report_path"]).json()
            if not report["provisional"] or (delayed and report["poll_seconds"] > 10):
                return report
            time.sleep(0.02)
        self.fail(f"Batch did not settle: {report}")

    def small(self):
        for name in self.config.evaluation.profiles:
            self.config.profiles[name].date_through = self.day

    def test_full_dual_run_with_gaps_and_four_independent_budgets(self):
        def cached(q, timeout):
            return self.cached.parse(payload(row(
                origin=q.origin, destination=q.destination, departure_at=f"{q.day}T08:00:00+08:00",
                price=340, transfers=1,
            )), q)

        def live(q, timeout):
            if self.live.search.await_count <= 4:
                return SearchResponse([], Outcome.INVALID, error="No identifiable result blocks")
            return SearchResponse([sample(q, price=340 if q.origin == "CAN" else 370)], Outcome.RESULTS)

        self.live.search.side_effect = live
        self.cached.search.side_effect = cached
        with self.client() as client:
            self.now -= timedelta(minutes=30)
            self.assertEqual(self.submit(client)["reason"], "not_due")
            self.now += timedelta(minutes=30)
            batch = self.submit(client)
            self.assertTrue(batch["follow"])
            self.assertFalse(self.submit(client)["follow"])
            report = self.report(client, batch)
            self.assertFalse(self.submit(client)["follow"])
            self.assertEqual([j["coverage"]["attempted"] for j in report["jobs"]], [24, 108, 32, 144])
            self.assertEqual([j["coverage"]["successful"] for j in report["jobs"]], [24, 104, 32, 144])
            self.assertEqual(self.cached.search.await_count, 56)
            self.assertEqual(len(set(call.args[0] for call in self.live.search.await_args_list)), 252)
            self.assertEqual(self.live.search.await_count, 252)
            self.assertEqual(report["offer_counts"]["cached"], 28)
            self.assertEqual(report["offer_counts"]["same_price"], 4)
            self.assertEqual(report["offer_counts"]["corroborated"], 0)
            self.assertEqual(report["offer_counts"]["cached_only"], 20)
            self.assertTrue(all(i["status"] == "INDICATIVE" for i in report["offers"]["cached"]))
            self.assertEqual(report["live_target_queries"], 36)
            self.assertEqual(report["best_live_minor"], 34000)
            self.assertEqual({int(k): v["selected"] for k, v in report["shadow"].items()},
                             {25: 25, 50: 50, 100: 100, 150: 150})
            for arm in report["shadow"].values():
                self.assertEqual(arm["observed"] + arm["unknown"], arm["selected"])
                self.assertEqual(arm["target_queries"] + arm["missed_observed_target_queries"], 36)
            core = batch["jobs"][1]["id"]
            proposals = client.get(f"/jobs/{core}/decisions?budget=25").json()
            self.assertEqual(sum(r["position"] is not None for r in proposals), 11)
            self.assertEqual(sum(r["reason"]["features"]["cached_lead"] for r in proposals), 12)
            self.assertEqual(client.get("/evaluation/results").json()[str(self.now.date())]["shadow"], report["shadow"])
            with self.store.connect() as db:
                # The 25-slot arm learns from its own 11 selected Core responses only.
                histories = load_history(db, "mock", "january-core", self.clock(), arm=25,
                                         start=self.now.astimezone(UTC).isoformat())
                self.assertEqual(sum(h.attempts for h in histories.values()), 11)
                self.assertEqual(db.execute("SELECT count(*) FROM notifications").fetchone()[0], 2)

    def test_offline_initial_check_survives_restart_and_catch_up_without_spending_live_slots(self):
        self.small()
        self.live.check_connectivity.side_effect = [OFFLINE, ONLINE, ONLINE]
        with self.client() as client:
            batch = self.submit(client)
            waiting = self.report(client, batch, delayed=True)
            self.assertGreaterEqual(waiting["poll_seconds"], 895)
            self.assertEqual(self.cached.search.await_count, 56)
            self.live.search.assert_not_awaited()
            self.assertEqual(len(client.get("/schedule").json()["queue"]), 2)
        self.now += timedelta(minutes=14)
        with self.client() as client:
            self.assertFalse(self.submit(client)["follow"])
            self.assertIsNone(self.store.next_job())
            self.live.check_connectivity.assert_awaited_once()
            self.now += timedelta(minutes=1, seconds=1)
            self.assertFalse(self.submit(client)["follow"])
            report = self.report(client, batch)
            self.assertEqual(self.live.search.await_count, 28)
            self.assertEqual(self.cached.search.await_count, 56)
            self.assertEqual([j["connection_delays"] for j in report["jobs"]], [0, 1, 0, 1])
            self.assertTrue(all(j["state"] == "completed" for j in report["jobs"]))

    def test_connection_lost_midway_resumes_remaining_core_without_replanning(self):
        self.small()
        self.live.check_connectivity.side_effect = [ONLINE, OFFLINE, ONLINE, ONLINE]
        self.live.search.side_effect = [SearchResponse([], Outcome.INVALID)] * 4 + [SearchResponse([], Outcome.EMPTY)] * 24
        with self.client() as client:
            batch = self.submit(client)
            self.report(client, batch, delayed=True)
            self.assertEqual(self.live.search.await_count, 4)
            job = batch["jobs"][1]["id"]
            first = client.get(f"/jobs/{job}/decisions?budget=25").json()
            self.now += timedelta(minutes=16)
            self.assertFalse(self.submit(client)["follow"])
            report = self.report(client, batch)
            core = report["jobs"][1]["coverage"]
            self.assertEqual((core["invalid"], core["empty"], core["deferred"]), (4, 8, 0))
            self.assertEqual(len(set(call.args[0] for call in self.live.search.await_args_list)), 28)
            last = client.get(f"/jobs/{job}/decisions?budget=25").json()
            self.assertEqual([r["decided_at"] for r in first], [r["decided_at"] for r in last])
            self.assertEqual(report["shadow"]["150"]["unknown"], 4)

    def test_google_restriction_stops_live_requests_but_not_aviasales(self):
        self.small()
        self.live.check_connectivity.return_value = Connectivity(status="blocked", reason="Access restricted")
        with self.client() as client:
            report = self.report(client, self.submit(client))
            self.assertEqual([j["state"] for j in report["jobs"]], ["completed", "blocked", "completed", "blocked"])
            self.live.search.assert_not_awaited()
            self.assertFalse(self.submit(client)["follow"])
            self.live.check_connectivity.assert_awaited_once()

    def test_expired_offline_batch_does_not_run_on_top_of_tomorrows_searches(self):
        self.small()
        self.live.check_connectivity.side_effect = [OFFLINE, ONLINE, ONLINE]
        with self.client() as client:
            old = self.submit(client)
            self.report(client, old, delayed=True)
            self.now += timedelta(days=1)
            # The next trigger can arrive before the worker has closed yesterday's queued jobs.
            today = self.submit(client)
            self.assertEqual(self.report(client, old)["jobs"][1]["state"], "partial")
            self.assertTrue(today["follow"])
            report = self.report(client, today)
            self.assertEqual(len(report["jobs"]), 4)
            self.assertEqual(report["status"], "completed")
            self.assertEqual(self.live.search.await_count, 28)

    def test_pending_limited_manual_job_cannot_replace_the_daily_plan(self):
        self.small()
        self.live.check_connectivity.side_effect = [OFFLINE, ONLINE, ONLINE, ONLINE]
        with self.client() as client:
            limited = client.post("/jobs", json={"profile": "january-core", "max_requests": 1}).json()
            self.report(client, {"report_path": "/monitor/" + limited["id"]}, delayed=True)
            self.now += timedelta(minutes=16)
            batch = self.submit(client)
            self.assertNotEqual(batch["jobs"][1]["id"], limited["id"])
            report = self.report(client, batch)
            self.assertEqual([j["coverage"]["successful"] for j in report["jobs"]], [24, 12, 32, 16])
            self.assertEqual(report["shadow"]["25"]["selected"], 25)
            self.assertEqual(self.live.search.await_count, 29)

    def test_targeted_core_catch_up_checks_connectivity_and_keeps_all_untried_slots(self):
        self.small()
        self.live.search.side_effect = [SearchResponse([], Outcome.INVALID)] * 4 + [SearchResponse([], Outcome.EMPTY)]
        targets = [{"origin": origin, "destination": dest, "day": str(self.day)} for origin, dest in
                   [("CGO", "BER"), ("CGO", "DUS"), ("CGO", "MUC"), ("XIY", "BER"), ("XIY", "FRA")]]
        with self.client() as client:
            job = client.post("/jobs/targeted", json={"profile": "january-core", "targets": targets,
                                                    "min_interval_seconds": 0}).json()
            report = self.report(client, {"report_path": "/monitor/" + job["id"]})
            self.assertEqual(report["jobs"][0]["coverage"]["attempted"], 5)
            self.assertEqual(self.live.check_connectivity.await_count, 2)

    def test_trial_window_uses_shanghai_dates_and_returns_to_live_only(self):
        self.small()
        with self.client() as client:
            self.now -= timedelta(days=1)
            self.assertEqual(client.get("/evaluation").json()["status"], "armed")
            before = self.report(client, self.submit(client))
            self.assertEqual(len(before["jobs"]), 2)
            self.now += timedelta(days=14)
            self.assertEqual(client.get("/evaluation").json()["status"], "active")
            manual = self.report(client, self.submit(client, "manual"))
            self.assertEqual(len(manual["jobs"]), 2)
            self.now += timedelta(days=1)
            self.assertEqual(client.get("/evaluation").json()["status"], "complete")
            after = self.report(client, self.submit(client))
            self.assertEqual(len(after["jobs"]), 2)
            self.assertEqual(after["shadow"], {})
            self.cached.search.assert_not_awaited()

    def test_unavailable_cached_adapter_does_not_skip_live_profiles(self):
        self.small()
        self.registry.entries["aviasales"].problem = "Missing token"
        with self.client() as client:
            batch = self.submit(client)
            self.assertEqual(len(batch["skipped"]), 2)
            report = self.report(client, batch)
            self.assertEqual(report["status"], "degraded")
            self.assertEqual(len(report["jobs"]), 2)
            self.assertEqual(self.live.search.await_count, 28)

    def test_completed_work_survives_lost_poll_and_has_one_delivery_claim(self):
        self.small()
        with self.client() as client:
            batch = self.submit(client)
            report = self.report(client, batch)
            self.assertEqual(report["status"], "completed")
        with self.client() as client:
            again = self.submit(client)
            self.assertFalse(again["follow"])
            self.assertTrue(again["recover"])
            self.assertEqual(self.report(client, again), report)
            path = batch["report_path"]
            token = client.post(path + "/claim").json()["claim"]
            self.assertTrue(token)
            self.assertFalse(client.post(path + "/claim").json()["claimed"])
            self.assertFalse(self.submit(client)["recover"])
            data = {"status": "delivered", "claim": token}
            for _ in range(2):
                self.assertEqual(client.post(path + "/outcome", json=data).status_code, 200)
            self.assertEqual(client.post(path + "/outcome", json={**data, "status": "failed"}).status_code, 409)
            self.assertFalse(self.submit(client)["recover"])
            self.assertEqual(client.get("/outbox").json(), [])
            self.assertEqual((self.live.search.await_count, self.cached.search.await_count), (28, 56))

    def test_failed_or_uncertain_delivery_requires_resolution(self):
        self.small()
        with self.client() as client:
            batch = self.submit(client)
            self.report(client, batch)
            path = batch["report_path"]
            token = client.post(path + "/claim").json()["claim"]
            client.post(path + "/outcome", json={"claim": token, "status": "failed"}).raise_for_status()
            self.assertFalse(self.submit(client)["recover"])
            self.assertEqual(client.get("/outbox").json()[0]["status"], "failed")
            client.post(path + "/resolve", json={"status": "pending"}).raise_for_status()
            self.assertTrue(self.submit(client)["recover"])
            self.assertNotEqual(client.post(path + "/claim").json()["claim"], token)
            self.assertEqual(client.post(path + "/outcome", json={"claim": token, "status": "delivered"}).status_code, 409)

    def test_before_schedule_manual_search_is_reused_and_not_scored_retroactively(self):
        self.small()
        with self.client() as client:
            self.now -= timedelta(minutes=45)
            self.report(client, self.submit(client, "manual"))
            self.now += timedelta(minutes=45)
            report = self.report(client, self.submit(client))
            self.assertEqual(len(report["jobs"]), 4)
            self.assertEqual(report["unscored_profiles"], self.config.evaluation.profiles)
            self.assertEqual(report["shadow"], {})
            self.assertEqual(self.live.search.await_count, 28)
            self.assertEqual(report, client.get("/evaluation/results").json()[str(self.now.date())])
            target = self.root / "manual.json"
            publish(self.database, target, self.config)
            self.assertEqual(report, json.loads(target.read_text())["monitor"]["reports"][str(self.now.date())])

    def test_no_valid_responses_or_expired_dates_are_not_success(self):
        self.small()
        self.registry.entries["aviasales"].limits.circuit_failures = 0
        self.live.search.return_value = self.cached.search.return_value = SearchResponse([], Outcome.INVALID)
        with self.client() as client:
            self.assertEqual(self.report(client, self.submit(client))["status"], "failed")
            self.now += timedelta(days=120)
            self.assertEqual(self.report(client, self.submit(client))["status"], "expired")

    def test_dashboard_updates_after_connectivity_delay_and_batch_completion(self):
        self.small()
        self.live.check_connectivity.side_effect = [OFFLINE, ONLINE, ONLINE]
        self.cached.search.side_effect = lambda q, timeout: self.cached.parse(payload(row(
            origin=q.origin, destination=q.destination, departure_at=f"{q.day}T08:00:00+08:00",
        )), q)
        target = self.root / "export" / "fares.json"
        day = str(self.now.date())
        delayed, completed = Event(), Event()

        def capture(*args):
            publish(*args)
            monitor = json.loads(target.read_text())["monitor"]
            if any(j["retry_at"] for j in monitor["pending"]):
                delayed.set()
            if day in monitor["reports"] and not monitor["reports"][day]["provisional"]:
                completed.set()

        with patch("analytics.export.publish", side_effect=capture), self.client(target) as client:
            batch = self.submit(client)
            self.assertTrue(delayed.wait(5))
            self.now += timedelta(minutes=16)
            self.assertFalse(self.submit(client)["follow"])
            self.assertTrue(completed.wait(5))
            data = json.loads(target.read_text())
            self.assertEqual(data["monitor"]["reports"][day], self.report(client, batch))
            self.assertEqual(len(data["rows"]), 28)
            self.assertEqual(len(data["cached"]), 56)
            self.assertFalse(data["monitor"]["pending"])
