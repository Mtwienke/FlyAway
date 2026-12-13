import unittest
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from flyaway.audit import readonly
from flyaway.backtest import Replay, Sample, replay
from flyaway.config import load_config
from flyaway.models import Outcome, SearchResponse
from flyaway.store import Store, utcnow
from test_flyaway import CONFIG, make_query, sample


class ReplayTests(unittest.TestCase):
    def test_strictly_prior_results_only(self):
        run = Replay("adaptive")
        now = utcnow()
        q = make_query(now.date())
        run.pending = [(q, Sample(now, True, 1, {"a"}, {"a": 12000})),
                       (q, Sample(now + timedelta(minutes=3), True, 1, {"a"}, {"a": 9000}))]
        run.reveal(now)
        self.assertEqual(run.history, {})
        run.reveal(now + timedelta(seconds=1))
        self.assertEqual(run.history[q].prices, [12000])
        self.assertIsNone(run.first_reduction)
        run.reveal()
        self.assertEqual(run.first_reduction, now + timedelta(minutes=3))

    def test_unobserved_counterfactuals_and_invariant_decisions(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        cfg, airports = load_config(CONFIG)
        store = Store(root / "test.sqlite")
        store.initialize(cfg, airports)
        p = cfg.profiles["january-expansion"]
        p.date_from = p.date_through = utcnow().date() + timedelta(days=1)
        for i in range(2):
            snapshot = dict(profile=p.model_dump(mode="json"), origins=["CAN", "HKG"],
                            destinations=["MUC", "FRA"], timezone="UTC", as_of=str(utcnow().date()))
            store.start_job("january-expansion", "mock", snapshot, "manual")
            job = store.next_job()
            q = make_query(p.date_from, "CAN", "FRA")
            result = SearchResponse([sample(q, price=300 - i * 10)], Outcome.RESULTS)
            store.finish_attempt(job, q, store.begin_attempt(job, q, "discovery"), "discovery", result,
                                 keep_raw=False, pause_seconds=None)
            store.finish_job(job["id"], "partial", "offline fixture")
        with readonly(store.path) as db:
            initial = replay(db, "january-expansion", "mock", 3)
        self.assertEqual(initial["observable_best_minor"], 29000)
        with store.connect(write=True) as db:
            db.execute("UPDATE observations SET data=json_set(data,'$.base_price.minor',5000) WHERE id=2")
        with readonly(store.path) as db:
            changed = replay(db, "january-expansion", "mock", 3)
        self.assertEqual(changed["observable_best_minor"], 5000)
        for name, run in initial["strategies"].items():
            self.assertEqual(run["decisions"], changed["strategies"][name]["decisions"])
            self.assertEqual(run["simulated_slots"], 6)
            self.assertGreaterEqual(run["unknown_outcomes"], 4)
            self.assertIsNone(run["first_qualifying_seconds"])
            self.assertIsNone(run["best_known_total_minor"])
