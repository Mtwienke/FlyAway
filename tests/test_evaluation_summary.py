import unittest

from scripts.evaluation_summary import summarize


class EvaluationSummaryTests(unittest.TestCase):
    def setUp(self):
        self.trial = {
            "configuration": {
                "start": "2026-12-15",
                "days": 5,
                "profiles": ["core"],
                "discovery_provider": "cache",
                "shadow_budgets": [25, 50],
            },
            "live_provider": "live",
            "schedule": {"timezone": "Asia/Shanghai"},
            "today": "2026-12-18",
            "end": "2026-12-19",
        }

    def report(self, day, gap):
        return {
            "provisional": False,
            "day": day,
            "jobs": [
                {
                    "profile": "core",
                    "provider": name,
                    "connection_delays": 0,
                    "coverage": dict(provider_requests=n, planned=n, successful=n - 1, empty=0, invalid=1, deferred=0),
                }
                for name, n in [("live", 50), ("cache", 5)]
            ],
            "best_live_minor": 34000,
            "live_target_queries": 1,
            "shadow": {
                str(budget): {
                    "selected": budget,
                    "observed": budget - 1,
                    "unknown": 1,
                    "regret_minor": gap if budget == 25 else 0,
                    "target_queries": int(budget == 50 or gap == 0),
                    "missed_observed_target_queries": int(budget == 25 and gap != 0),
                }
                for budget in (25, 50)
            },
        }

    def test_partial_coverage_and_no_prices_are_not_imputed_or_silently_removed(self):
        days = {f"2026-12-{n}": self.report(f"2026-12-{n}", gap) for n, gap in enumerate([0, 4400, None, 0], 15)}
        del days["2026-12-18"]["shadow"]["50"]
        text = summarize(self.trial, days)
        self.assertIn("2026-12-18: incomplete shadow plan", text)
        self.assertIn("2026-12-19: upcoming", text)
        self.assertIn("| live | 4 | 200 | 196 / 200 |", text)
        self.assertIn("| 25 | 75 | 3 | 1 | 2 | 2 | 22.00 |", text)
        self.assertIn("| 50 | 150 | 3 | 3 | 0 | 3 | 0.00 |", text)

    def test_incomplete_and_mismatched_exports(self):
        data = {"2026-12-18": {"provisional": True}}
        text = summarize(self.trial, data)
        self.assertIn("in progress", text)
        self.assertIn("No finished reports", text)
        data["2026-12-15"] = {**self.report("2026-12-15", 0), "synthetic": True}
        with self.assertRaises(ValueError):
            summarize(self.trial, data)
        data["2026-12-15"] = self.report("2026-12-15", 0)
        data["2026-12-15"]["jobs"].pop()
        self.assertIn("missing or repeated provider job", summarize(self.trial, data))
