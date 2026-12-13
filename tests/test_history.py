import json
import sqlite3
import unittest
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from flyaway.audit import inventory, readonly
from flyaway.config import load_config
from flyaway.matching import fare_key, physical_key, similarity
from flyaway.migrate import initialize
from flyaway.report import pareto
from flyaway.search import assess, matches, plan
from flyaway.store import Store
from test_flyaway import CONFIG, make_query, sample


class HistoryTests(unittest.TestCase):
    def setUp(self):
        config, _ = load_config(CONFIG)
        self.profile = config.profiles["january-core"]
        self.q = make_query(self.profile.date_from)

    def test_v2_upgrade_rehearses_and_preserves_every_original_table(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "history.sqlite"
        with closing(sqlite3.connect(path)) as db:
            for name in ("schema.sql", "schema_002.sql"):
                db.executescript((CONFIG.parent / "flyaway" / name).read_text())
            when = "2021-01-02T03:04:05+00:00"
            offer = sample(self.q)
            provider = "fast-flights-playwright"
            db.execute("INSERT INTO profiles VALUES ('p','{}')")
            db.execute("INSERT INTO jobs(id,profile,provider,state,source,snapshot,created_at,finished_at) "
                       "VALUES ('j','p',?,'completed','schedule','{}',?,?)", (provider, when, when))
            key = self.q.key(provider, "p")
            db.execute("INSERT INTO queries VALUES (?,'p',?,?,?,?,?)",
                       (key, provider, self.q.model_dump_json(exclude_defaults=True), when, when, 31000))
            db.execute("INSERT INTO attempts VALUES(1,'j',?,'discovery',?,?,'results',1,NULL,NULL)", (key, when, when))
            db.execute("INSERT INTO itineraries VALUES ('i',?,1,'{}',?)", (provider, when))
            db.execute("INSERT INTO observations VALUES(1,'i',1,?,NULL,31000,NULL,'EUR',NULL,?,NULL)",
                       (when, offer.model_dump_json()))
            db.commit()
            before = inventory(db)
        initialize(path)
        initialize(path)
        folder, = path.parent.glob("backup-v*")
        self.assertEqual(json.loads((folder / "inventory.json").read_text()), before)
        with readonly(folder / "before.sqlite") as db:
            self.assertEqual(inventory(db), before)
        store = Store(path)
        store.prune(load_config(CONFIG)[0].retention)
        with readonly(path) as db:
            after = inventory(db)
            self.assertEqual(after["version"], 3)
            self.assertEqual(db.execute("SELECT provider FROM observation_sources").fetchone()[0], provider)
            for name, old in before["tables"].items():
                if name != "queries":  # rotation cache can expire
                    self.assertEqual(old, after["tables"][name])
        self.assertEqual(store.progress("p", provider)[self.q].last_success, when)
        store.enrich("i", "test-catalogue", {"terminal": "2"})
        with readonly(path) as db:
            self.assertEqual(db.execute("SELECT source FROM enrichments").fetchone()[0], "test-catalogue")
            self.assertEqual(db.execute("SELECT provider FROM observation_sources").fetchone()[0], provider)

    def test_codeshare_and_uncertain_match_preserve_fare_conditions(self):
        a = sample(self.q)
        b = a.model_copy(deep=True)
        b.segments[0].airline = "YY"
        b.segments[0].operating_airline = "ZZ"
        b.segments[0].operating_number = "100"
        self.assertEqual(similarity(a, b), "same_itinerary")
        self.assertNotEqual(fare_key(a, "a", self.q), fare_key(b, "b", self.q))
        b = a.model_copy(update={"fare_family": "flex"})
        self.assertEqual(physical_key(a), physical_key(b))
        self.assertNotEqual(fare_key(a, "a", self.q), fare_key(b, "a", self.q))
        self.assertEqual(similarity(a, a.model_copy(update={"segments": []})), "uncertain")

    def test_overnight_local_dates_offsets_and_operating_carrier_recheck(self):
        a = sample(self.q, bags=True)
        s = a.segments[0]
        a.departure = s.departure = datetime.fromisoformat(f"{self.q.day}T23:40:00+08:00")
        a.arrival = s.arrival = datetime.fromisoformat(f"{self.q.day + timedelta(days=1)}T05:30:00+01:00")
        b = a.model_copy(deep=True)
        b.segments[0].departure = s.departure.astimezone(UTC)
        b.segments[0].arrival = s.arrival.astimezone(UTC)
        self.assertEqual(similarity(a, b), "same_itinerary")
        self.assertEqual(s.arrival - s.departure, timedelta(hours=12, minutes=50))
        other = a.model_copy(deep=True)
        other.segments[0].operating_airline = "YY"
        other.segments[0].operating_number = "51"
        self.assertFalse(matches(a, other, "mock"))

    def test_preferences_and_frontier(self):
        self.profile.preferences.max_stops = 0
        self.profile.preferences.allow_self_transfer = False
        offer = sample(self.q)
        self.assertIn("stop count", assess(offer, self.profile).unknown)
        offer.self_transfer = True
        self.assertIn("self-transfer", assess(offer, self.profile).failed)
        items = [dict(observation_id=i, failed=[], expired=False, verification="partial",
                      total_minor=None, base_minor=p, offer=dict(duration_minutes=d, stops=s))
                 for i, (p, d, s) in enumerate([(200, 300, 1), (250, 400, 1), (300, 200, 0)])]
        self.assertEqual(pareto(items), [0, 2])

    def test_flexible_roundtrips_and_passenger_mix(self):
        p = self.profile
        p.date_through = p.date_from + timedelta(days=1)
        p.trip, p.return_from, p.return_through = "round-trip", p.date_from, p.date_through
        p.adults, p.children, p.infants = 2, 1, 1
        searches = list(plan(p, ["XIY", "HKG"], ["FRA"], p.date_from))
        self.assertEqual(len(searches), 6)
        self.assertTrue(all(q.return_day >= q.day and q.children == q.infants == 1 for q in searches))
