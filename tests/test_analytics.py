import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from analytics.export import publish, snapshot

SCHEMA = Path(__file__).resolve().parents[1] / "flyaway" / "schema.sql"


class AnalyticsExportTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.path = Path(directory) / "flyaway.sqlite"
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.executescript(SCHEMA.read_text())

    def attempt(self, time, *, state="results", kind="discovery", profile="main", origin="CAN"):
        timestamp = f"2026-06-20T{time}+00:00"
        query_id = f"{profile}-{origin}"
        query = {"origin": origin, "destination": "MUC", "day": "2026-07-14",
                 "adults": 1, "cabin": "economy", "currency": "EUR"}
        self.db.execute("INSERT OR IGNORE INTO profiles VALUES (?, '{}')", (profile,))
        self.db.execute(
            """INSERT OR IGNORE INTO jobs(id,profile,provider,state,source,snapshot,created_at)
               VALUES (?,?,'mock','completed','manual','{}',?)""", (profile, profile, timestamp),
        )
        self.db.execute(
            "INSERT OR IGNORE INTO queries(id,profile,provider,data) VALUES (?,?,'mock',?)",
            (query_id, profile, json.dumps(query)),
        )
        return self.db.execute(
            "INSERT INTO attempts(job,query,kind,started_at,finished_at,state) VALUES (?,?,?,?,?,?)",
            (profile, query_id, kind, timestamp, timestamp, state),
        ).lastrowid

    def offer(self, attempt, price, *, duration=1000, currency="EUR", indicative=False, origin="CAN"):
        data = {"origin": origin, "destination": "MUC", "departure_day": "2026-07-14",
                "duration_minutes": duration, "indicative": indicative,
                "segments": [{"airline": "ZZ", "flight_number": "123"}]}
        self.db.execute("INSERT OR IGNORE INTO itineraries VALUES ('sample','mock',1,'{}','2026-06-20')")
        self.db.execute(
            """INSERT INTO observations(itinerary,attempt,retrieved_at,base_minor,currency,data)
               SELECT 'sample', id, finished_at, ?, ?, ? FROM attempts WHERE id = ?""",
            (price, currency, json.dumps(data), attempt),
        )

    def exported(self):
        self.db.commit()
        return snapshot(self.path)["rows"]

    def test_latest_valid_response_per_berlin_day_across_profiles(self):
        self.offer(self.attempt("21:50:00"), 29000)
        chosen = self.attempt("21:55:00", profile="second")
        self.offer(chosen, 34000)
        self.offer(self.attempt("21:57:00", kind="verification"), 10000)
        self.attempt("21:59:00", state="failed")
        self.offer(self.attempt("22:01:00"), 31000)
        self.attempt("22:05:00", state="empty")

        day_one, day_two = self.exported()
        self.assertEqual((day_one["research_day"], day_one["price_minor"]), ("2026-06-20", 34000))
        self.assertEqual(day_one["attempt_id"], chosen)
        self.assertEqual(day_one["latest_attempt_state"], "failed")
        self.assertEqual(day_one["flights"], "ZZ123")
        self.assertEqual((day_two["research_day"], day_two["status"]), ("2026-06-21", "empty"))
        self.assertIsNone(day_two["price_minor"])

    def test_cheapest_eligible_fare_and_distinct_missing_outcomes(self):
        attempt = self.attempt("21:50:00")
        self.offer(attempt, 6000, currency="USD")
        self.offer(attempt, 9000, duration=2401)
        self.offer(attempt, 8000, duration=None)
        self.offer(attempt, 7000, indicative=True)
        self.offer(attempt, 5000, origin="PVG")
        self.offer(attempt, 34000, duration=2400)
        self.offer(attempt, 34000, duration=2200)
        self.offer(attempt, 34500, duration=900)
        self.offer(self.attempt("21:51:00", origin="PVG"), 10000, duration=2600, origin="PVG")
        self.attempt("21:52:00", origin="XIY", state="invalid")

        can, pvg, xiy = self.exported()
        self.assertEqual((can["status"], can["price_minor"], can["duration_minutes"]), ("priced", 34000, 2200))
        self.assertEqual((pvg["status"], pvg["price_minor"]), ("no_eligible_fare", None))
        self.assertEqual((xiy["status"], xiy["price_minor"]), ("invalid", None))

    def test_monthly_indications_are_separate_by_market_and_actual_travel_date(self):
        self.offer(self.attempt("09:00:00"), 35000)
        for market, price in (("ru", 30900), ("us", 32300)):
            attempt = self.attempt("09:30:00", profile=market)
            self.db.execute("""
                UPDATE queries SET data=json_set(data,'$.day','2026-07-07','$.through','2026-07-15','$.market',?)
                WHERE profile=?
            """, (market, market))
            self.offer(attempt, price, indicative=True)
            self.offer(attempt, 37000, indicative=True)
            self.offer(attempt, 18000, indicative=True)
            self.db.execute("UPDATE observations SET data=json_set(data,'$.departure_day','2026-07-23') "
                            "WHERE base_minor=18000")
            self.offer(attempt, 10000, indicative=True)
            self.db.execute("UPDATE observations SET data=json_set(data,'$.expires_at','2026-06-20T09:00:00Z') "
                            "WHERE base_minor=10000")
        self.db.commit()
        data = snapshot(self.path)
        self.assertEqual([r["price_minor"] for r in data["rows"]], [35000])
        self.assertEqual([(r["market"], r["departure_day"], r["price_minor"]) for r in data["cached"]],
                         [("ru", "2026-07-14", 30900), ("us", "2026-07-14", 32300)])
        self.attempt("10:00:00", profile="us", state="empty")
        self.db.commit()
        self.assertEqual([r["market"] for r in snapshot(self.path)["cached"]], ["ru"])

    def test_failed_publication_preserves_the_previous_snapshot(self):
        target = self.path.with_name("fares.json")
        publish(self.path, target, None)
        original = target.read_bytes()
        with patch("analytics.export.json.dump", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                publish(self.path, target, None)
        self.assertEqual(target.read_bytes(), original)
        self.assertFalse(list(target.parent.glob(".fares-*")))
