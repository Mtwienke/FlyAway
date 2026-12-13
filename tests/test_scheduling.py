import asyncio
import json
import unittest
from collections import Counter
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from flyaway.config import Limits, load_config
from flyaway.models import Outcome, SearchResponse
from flyaway.planning import load_history
from flyaway.report import results
from flyaway.runner import Execution
from flyaway.scheduling import STRATEGIES, Context, History
from flyaway.search import plan
from flyaway.store import Store, utcnow
from test_aviasales import Aviasales, payload, query, row
from test_flyaway import CONFIG, FixtureProvider


class SchedulingTests(unittest.TestCase):
    def setUp(self):
        config, airports = load_config(CONFIG)
        p = self.profile = config.profiles["january-expansion"]
        self.store = Store(Path(self.enterContext(TemporaryDirectory())) / "db.sqlite")
        self.now = utcnow()
        p.date_from = self.now.date() + timedelta(days=30)
        p.date_through = p.date_from + timedelta(days=8)
        p.search.min_interval_seconds = 0
        self.store.initialize(config, airports)
        self.queries = list(plan(p, ["CAN", "HKG"], ["MUC", "FRA"], self.now.date()))
        self.ctx = Context(p, self.now, 20)
        self.adaptive = STRATEGIES["adaptive"]

    def start(self, provider="mock"):
        snapshot = dict(profile=self.profile.model_dump(mode="json"), origins=["CAN", "HKG"],
                        destinations=["MUC", "FRA"], timezone="UTC", as_of=str(self.now.date()))
        self.store.start_job("january-expansion", provider, snapshot, "manual")
        return self.store.next_job()

    def test_seed_allocation_and_exploration(self):
        selection = self.adaptive.select(self.queries, self.ctx)
        self.assertEqual(selection, self.adaptive.select(self.queries, self.ctx))
        self.assertEqual(Counter(d.reason for d in selection.chosen), dict(exploit=12, explore=5, coverage=3))
        self.assertEqual(len({d.query for d in selection.chosen}), 20)
        self.profile.search.optimization.seed += 1
        self.assertNotEqual(selection.chosen, self.adaptive.select(self.queries, self.ctx).chosen)
        self.ctx.history = {q: History(attempts=10) for q in self.queries[:-1]}
        self.profile.search.optimization.exploit = 0
        self.profile.search.optimization.explore = 1
        self.assertEqual(self.adaptive.select(self.queries, self.ctx).chosen[0].query, self.queries[-1])

    def test_overdue_expensive_failure_and_cache_holds(self):
        q = self.queries[0]
        self.ctx.history[q] = History(attempted=self.now - timedelta(days=5), attempts=8, prices=[9999999])
        self.ctx.budget = 1
        choice = self.adaptive.select(self.queries, self.ctx)
        self.assertEqual(choice.chosen[0].query, q)
        self.assertIn("Coverage at risk", choice.warning)
        self.ctx.cached = True
        self.ctx.history[q] = History(attempted=self.now - timedelta(minutes=90), repeats=2)
        self.ctx.limits = Limits(min_refresh_seconds=3600)
        self.assertEqual(self.adaptive.select([q], self.ctx).chosen, [])
        self.assertEqual(len(STRATEGIES["uniform"].select([q], self.ctx).chosen), 1)

    def test_deadlines_reserve_capacity_before_starvation(self):
        self.ctx.first_seen = self.now - timedelta(hours=49)
        self.ctx.budget = 2
        self.ctx.history = {q: History(attempted=self.now - timedelta(hours=6), prices=[100])
                            for q in self.queries[2:6]}
        decisions = self.adaptive.select(self.queries[:6], self.ctx).chosen
        self.assertEqual({d.query for d in decisions}, set(self.queries[:2]))
        self.assertEqual({d.reason for d in decisions}, {"coverage deadline"})

    def test_shadow_only_executes_original_plan(self):
        self.profile.search.optimization.strategy = "shadow"
        self.profile.search.max_requests = 3
        job = self.start()
        mock = FixtureProvider(*[SearchResponse([], Outcome.EMPTY)] * 3)
        execution = Execution(self.store, job, mock, True)
        state, reason = asyncio.run(execution.run())
        self.store.finish_job(job["id"], state, reason)
        actual = [call.args[0] for call in mock.search.await_args_list]
        self.assertEqual(actual, [d.query for d in STRATEGIES["current"].select(
            self.queries, Context(self.profile, self.now, 3)).chosen])
        with self.store.connect() as db:
            shadow = list(db.execute("SELECT * FROM decisions WHERE shadow=1 AND position IS NOT NULL"))
            self.assertEqual(len(shadow), 3)
            self.assertIn("price", json.loads(shadow[0]["reason"])["features"])
        self.assertTrue(results(self.store, self.store.job(job["id"]))["scheduling_warnings"])

    def test_optional_cached_lead_uses_one_live_slot_and_preserves_quote(self):
        self.profile.search.optimization.verify_cached = True
        self.profile.search.optimization.strategy = "adaptive"
        self.profile.search.max_requests = 1
        q = query(day=self.profile.date_from)
        api = Aviasales("placeholder")
        for i in range(2):
            job = self.start("aviasales")
            r = api.parse(payload(row(departure_at=f"{q.day}T12:00:00+08:00")), q)
            self.store.finish_attempt(job, q, self.store.begin_attempt(job, q, "discovery"), "discovery",
                                      r, keep_raw=False, pause_seconds=None)
            self.store.finish_job(job["id"], "completed", "fixture")
        mock = FixtureProvider(SearchResponse([], Outcome.EMPTY))
        execution = Execution(self.store, self.start(), mock, False)
        asyncio.run(execution.run())
        mock.search.assert_awaited_once()
        self.assertEqual(mock.search.await_args.args[0], self.queries[0])
        with self.store.connect() as db:
            h = load_history(db, "aviasales", "january-expansion", utcnow())[q]
            self.assertEqual(h.prices, [31010])
            self.assertEqual(db.execute("SELECT outcome FROM verifications").fetchone()[0], "not_reproduced")
            self.assertEqual(db.execute("SELECT count(*) FROM observations WHERE verification_status='INDICATIVE'").fetchone()[0], 2)
