import asyncio
import base64
import gzip
import json
import sqlite3
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from fast_flights.pb.flights_pb2 import Info
from fastapi.testclient import TestClient

from flyaway.api import create_app
from flyaway.config import load_config
from flyaway.fast_flights_provider import FastFlights, PriceToken, parse_response, quoted_currency
from flyaway.models import Baggage, FieldState, Offer, Outcome, Query, SearchResponse, Segment, Verification, parse_money
from flyaway.report import coverage, results
from flyaway.runner import Execution
from flyaway.search import Progress, assess, matches, order_queries, plan
from flyaway.store import Store, utcnow

CONFIG = Path(__file__).resolve().parents[1] / "config"


class FixtureProvider:
    identifier = "mock"

    def __init__(self, *responses: SearchResponse):
        self.search = AsyncMock(side_effect=responses)

    def get_provider_capabilities(self) -> dict:
        return {"fixture": True}

    def generate_search_link(self, query: Query) -> str:
        return FastFlights().generate_search_link(query)


def make_query(day, origin="XIY", destination="FRA") -> Query:
    return Query(origin=origin, destination=destination, day=day, adults=1, cabin="economy", currency="EUR", language="en")


def sample(query: Query, *, price: int = 310, number: str = "100", bags: bool = False) -> Offer:
    departure = datetime.fromisoformat(f"{query.day}T08:00:00")
    arrival = departure + timedelta(hours=12)
    return Offer(
        origin=query.origin, destination=query.destination, departure_day=query.day, departure=departure, arrival=arrival,
        duration_minutes=1200, base_price=parse_money(price, "EUR"),
        baggage=Baggage(
            cabin_state=FieldState.CONFIRMED, checked_state=FieldState.CONFIRMED,
            cabin_bags=1, checked_bags=1, checked_kg_per_bag=23, evidence="synthetic fare evidence"
        ) if bags else Baggage(),
        total_price=parse_money(price + 5, "EUR") if bags else None,
        segments=[Segment(
            origin=query.origin, destination=query.destination, departure=departure, arrival=arrival,
            airline="ZZ", flight_number=number,
        )],
    )


def payload(group_a, group_b) -> bytes:
    data = [None, None, [group_a], [group_b]]
    return f'<script class="ds:1">AF_initDataCallback({{data:{json.dumps(data)},sideChannel:{{}}}});</script>'.encode()


def provider_row(query: Query, flight_number: str = "123") -> list:
    day = [query.day.year, query.day.month, query.day.day]
    segment = [None] * 23
    fields = {
        3: query.origin, 6: query.destination, 8: [None, 31], 10: [8], 11: 778, 20: day,
        21: day, 22: ["ZZ", flight_number, None, "Fixture Air"],
    }
    for key, value in fields.items():
        segment[key] = value
    itinerary = ["ZZ", ["Fixture Air"], [segment], query.origin, day, [None, 31], query.destination, day, [8], 778]
    token = PriceToken()
    token.money.currency = "EUR"
    return [itinerary, [[None, 311], base64.b64encode(token.SerializeToString()).decode()]]


class ModelTests(unittest.TestCase):
    def setUp(self):
        config, self.airports = load_config(CONFIG)
        self.profile = config.profiles[config.default_profile]
        self.query = make_query(self.profile.date_from)

    def test_catalogue_and_inclusive_space(self):
        origins = self.profile.origins.resolve(self.airports)
        destinations = self.profile.destinations.resolve(self.airports)
        self.assertIn("HKG", origins)
        self.assertIn("FMM", destinations)
        self.assertGreater(len(origins), 31)
        small = list(plan(self.profile, ["XIY", "HKG"], ["FRA"], self.profile.date_from))
        self.assertEqual(len(small), 22)
        self.assertEqual({query.day for query in small}, {
            self.profile.date_from + timedelta(days=index) for index in range(11)
        })

    def test_expired_departure_dates(self):
        self.assertEqual(list(plan(self.profile, ["XIY"], ["FRA"], self.profile.date_through)), [
            make_query(self.profile.date_through)
        ])
        self.assertEqual(list(plan(self.profile, ["XIY"], ["FRA"], self.profile.date_through + timedelta(days=1))), [])

    def test_order_and_rotation_comprehensive_vs_prioritized(self):
        others = [make_query(self.query.day, origin) for origin in ("ACX", "PEK", "CGO")]
        history = {self.query: Progress("2027-01-03", "2027-01-03", 29000)}
        combos = [*others, self.query]
        first = order_queries(combos, self.profile, history, 0, 4)
        forced = order_queries(combos, self.profile, history, 3, 4)
        self.assertEqual(first[0], self.query)
        self.assertEqual(forced[0], others[0])
        self.assertEqual(order_queries(combos, self.profile, history, 0, 2), first[:2])
        self.profile.search.mode = "comprehensive"
        self.assertEqual(order_queries(combos, self.profile, {}, 0, 4)[0], self.query)
        self.assertEqual(order_queries(combos, self.profile, history, 0, 4)[-1], self.query)

    def test_money_without_float_or_guessed_fx(self):
        self.assertEqual(parse_money("350.09", "EUR").minor, 35009)
        self.assertEqual(parse_money(350, "JPY").minor, 350)
        for value, currency in [("350.009", "EUR"), (1.1, "EUR"), ("3,50", "EUR"), (1, None), ("inf", "USD")]:
            self.assertIsNone(parse_money(value, currency))
        offer = sample(self.query)
        offer.base_price = parse_money("200", "USD")
        self.assertIn("displayed price in configured currency", assess(offer, self.profile).unknown)

    def test_duration_baggage_and_freshness(self):
        full = sample(self.query, bags=True)
        full.duration_minutes = 2400
        self.assertEqual(assess(full, self.profile, recheck="matched").verification, Verification.VERIFIED)
        self.assertEqual(assess(full, self.profile, recheck="matched", recent=False).verification, Verification.INDICATIVE)
        full.duration_minutes = 2401
        full.baggage.checked_kg_per_bag = 19
        assessment = assess(full, self.profile, recheck="matched")
        self.assertEqual(len(assessment.failed), 2)
        self.assertNotEqual(assessment.verification, Verification.VERIFIED)
        partial = assess(sample(self.query), self.profile, recheck="matched")
        self.assertEqual(partial.verification, Verification.PARTIALLY_VERIFIED)
        self.assertTrue(partial.promising)
        self.assertIn("1 checked baggage item(s) of at least 20 kg per bag", partial.unknown)
        full.baggage.cabin_state = FieldState.UNAVAILABLE
        self.assertIn("required cabin baggage unavailable", assess(full, self.profile).failed)

    def test_itinerary_fingerprint_uses_all_segments_and_times(self):
        offer = sample(self.query)
        cheaper = sample(self.query, price=300)
        different = sample(self.query, number="222")
        self.assertEqual(offer.identity("mock"), cheaper.identity("mock"))
        self.assertNotEqual(offer.identity("mock"), different.identity("mock"))
        self.assertFalse(matches(offer, cheaper, "mock"))
        self.assertTrue(matches(offer, offer, "mock"))
        offer.segments[0].flight_number = None
        self.assertIsNone(offer.identity("mock"))

    def test_provider_parses_both_blocks_and_handles_missing_fields(self):
        row = provider_row(self.query)
        malformed = [{"layout": "changed"}]
        missing = provider_row(self.query, "321")
        missing[0][9] = None
        missing[0][2][0][22] = None
        missing[1][1] = None
        result = parse_response(payload([row], [missing]), self.query, "https://example.test/search")
        self.assertEqual(result.outcome, Outcome.RESULTS)
        known, unknown = result.offers
        self.assertEqual(known.base_price.minor, 31100)
        self.assertEqual(known.segments[0].departure.hour, 0)
        self.assertEqual(known.segments[0].departure.minute, 31)
        self.assertEqual(known.segments[0].arrival.minute, 0)
        self.assertEqual(known.segments[0].flight_number, "123")
        self.assertEqual(known.baggage.checked_state, FieldState.UNKNOWN)
        self.assertIsNone(known.booking_url)
        self.assertIsNone(unknown.base_price)
        self.assertIsNone(unknown.duration_minutes)
        self.assertIsNone(unknown.identity("fast-flights"))
        self.assertEqual(unknown.quoted_amount, "311")
        self.assertEqual(parse_response(payload([row], malformed), self.query, "").outcome, Outcome.INVALID)
        self.assertEqual(parse_response(payload([], []), self.query, "").outcome, Outcome.EMPTY)
        self.assertEqual(parse_response(payload(None, None), self.query, "").outcome, Outcome.INVALID)
        self.assertEqual(parse_response(b"<title>Before you continue to Google</title>", self.query, "").outcome, Outcome.BLOCKED)
        upstream_error = b"""<script class="ds:1">
        AF_initDataCallback({key:'ds:1', data:[13,null,[]],errorHasStatus: true,});
        </script>"""
        result = parse_response(upstream_error, self.query, "")
        self.assertEqual(result.outcome, Outcome.FAILED)
        self.assertIn("code 13", result.error)

    def test_currency_token_from_public_source_sample_and_search_link(self):
        encoded = "CjRIZ1JxalczRGRjanNBR2M4M1FCRy0tLS0tLS0tLWVmYmZnOEFBQUFBR21wMTg4RDRobENBEgxTSzY3NnxTSzI1MTMaCgjQahACGgNFVVI4HXDCew=="
        self.assertEqual(quoted_currency(encoded), "EUR")
        link = urlsplit(FastFlights().generate_search_link(self.query))
        params = parse_qs(link.query)
        self.assertEqual(link.hostname, "www.google.com")
        self.assertEqual(params["curr"], ["EUR"])
        message = Info.FromString(base64.b64decode(params["tfs"][0]))
        self.assertEqual(message.data[0].from_airport.airport, self.query.origin)
        self.assertEqual(message.data[0].to_airport.airport, self.query.destination)
        self.assertEqual(message.data[0].date, str(self.query.day))
        self.assertEqual(message.trip, 2)


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "data.sqlite")
        self.config, airports = load_config(CONFIG)
        self.profile_id = self.config.default_profile
        self.profile = self.config.profiles[self.profile_id]
        self.profile.date_from = utcnow().date() + timedelta(days=5)
        self.profile.date_through = self.profile.date_from + timedelta(days=1)
        self.profile.search.max_rechecks = 0
        self.query = make_query(self.profile.date_from)
        self.store.initialize(self.config, airports)

    def start(self) -> sqlite3.Row:
        snapshot = {
            "profile": self.profile.model_dump(mode="json"), "as_of": utcnow().date().isoformat(),
            "origins": ["XIY"], "destinations": ["FRA", "BER"], "timezone": "Asia/Shanghai",
        }
        job_id, created, _ = self.store.start_job(self.profile_id, "mock", snapshot, "manual")
        self.assertTrue(created)
        self.assertEqual(self.store.next_job()["id"], job_id)
        return self.store.job(job_id)

    def save(self, job: sqlite3.Row, query: Query, result: SearchResponse, kind: str = "discovery") -> tuple[int, list[int]]:
        attempt = self.store.begin_attempt(job, query, kind)
        return attempt, self.store.finish_attempt(job, query, attempt, kind, result, keep_raw=True, pause_seconds=None)

    def test_coverage_with_results_empty_failed_blocked_and_budget(self):
        job = self.start()
        self.save(job, self.query, SearchResponse([], Outcome.EMPTY))
        self.save(job, self.query.model_copy(update={"destination": "BER"}), SearchResponse([], Outcome.BLOCKED, error="429"))
        counts, errors = coverage(self.store, job)
        self.assertEqual((counts["planned"], counts["attempted"], counts["successful"], counts["failed"]), (4, 2, 1, 1))
        self.assertEqual((counts["deferred"], counts["empty"], counts["coverage_percent"]), (2, 1, 25.0))
        self.assertEqual(errors[0]["state"], "blocked")

    def test_recovery_keeps_saved_observations_and_last_success(self):
        job = self.start()
        offer = sample(self.query)
        first, _ = self.save(job, self.query, SearchResponse([offer], Outcome.RESULTS, raw=b"fixture"))
        pending = self.query.model_copy(update={"destination": "BER"})
        self.store.begin_attempt(job, pending, "discovery")
        snapshot = json.loads(job["snapshot"])
        overlapping = self.store.start_job(self.profile_id, "mock", snapshot, "manual")
        self.assertEqual(overlapping, (job["id"], False, "existing_job"))
        self.store.recover()
        recovered = self.store.job(job["id"])
        self.assertEqual(recovered["state"], "interrupted")
        counts, _ = coverage(self.store, recovered)
        self.assertEqual((counts["successful"], counts["interrupted"], counts["provider_requests_unknown"]), (1, 1, 1))
        progress = self.store.progress(self.profile_id, "mock")
        self.assertIsNotNone(progress[self.query].last_success)
        self.assertIsNone(progress[pending].last_success)
        self.assertEqual(self.store.raw(first), b"fixture")
        self.assertEqual(self.start()["state"], "running")

    def test_notification_dedup_and_price_history_across_executions(self):
        payloads = []
        for price in (300, 300, 293, 279):
            job = self.start()
            offer = sample(self.query, price=price, bags=True)
            _, discovered = self.save(job, self.query, SearchResponse([offer, offer], Outcome.RESULTS))
            verify, _ = self.save(job, self.query, SearchResponse([offer], Outcome.RESULTS), "verification")
            for observation in discovered:
                self.store.verification(observation, verify, utcnow().isoformat(), "matched", "fixture")
            self.store.finish_job(job["id"], "partial", "Fixture")
            report = results(self.store, self.store.job(job["id"]))
            payloads.append(report)
            self.assertEqual(report["coverage"]["returned_itineraries"], 2)
            self.assertEqual(report["coverage"]["unique_itineraries"], 1)
            self.assertEqual(report["coverage"]["verified_offers"], 1)
        self.assertEqual([[n["kind"] for n in p["notifications"]] for p in payloads], [
            ["summary", "verified_alert"], [], [], ["verified_alert"],
        ])
        self.assertEqual(payloads[-1]["price_changes"][0]["base_change_minor"], -1400)
        with self.store.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM itineraries").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0], 12)

    def test_retry_uses_backoff_and_consumes_request_slots(self):
        self.profile.search.max_requests = 3
        self.profile.search.retry_limit = 2
        self.profile.search.backoff_seconds = 3
        job = self.start()
        failed = SearchResponse([], Outcome.FAILED, error="timeout", retryable=True)
        provider = FixtureProvider(failed, failed, SearchResponse([], Outcome.EMPTY))
        execution = Execution(self.store, job, provider, True)
        with patch("flyaway.runner.asyncio.sleep", new_callable=AsyncMock) as sleep:
            asyncio.run(execution.discover(self.query))
        self.assertEqual(provider.search.await_count, 3)
        self.assertIn(3, [call.args[0] for call in sleep.await_args_list])
        self.assertIn(6, [call.args[0] for call in sleep.await_args_list])
        self.assertFalse(execution.can_start())
        counts, _ = coverage(self.store, job)
        self.assertEqual((counts["attempted"], counts["successful"], counts["provider_requests"]), (1, 1, 3))

    def test_restriction_pauses_later_jobs_without_sending_requests(self):
        job = self.start()
        provider = FixtureProvider(SearchResponse([], Outcome.BLOCKED, error="HTTP 429", retry_after=999999))
        execution = Execution(self.store, job, provider, True)
        self.assertEqual(asyncio.run(execution.run())[0], "blocked")
        self.assertEqual(provider.search.await_count, 1)
        self.store.finish_job(job["id"], "blocked", "Fixture")
        blocked = self.start()
        execution = Execution(self.store, blocked, provider, True)
        self.assertEqual(asyncio.run(execution.run())[0], "blocked")
        self.assertEqual(provider.search.await_count, 1)

    def test_execution_stops_after_consecutive_failed_searches(self):
        self.profile.search.max_consecutive_failures = 2
        self.profile.search.retry_limit = 0
        job = self.start()
        provider = FixtureProvider(
            SearchResponse([], Outcome.FAILED, error="Upstream error"),
            SearchResponse([], Outcome.INVALID, error="Unexpected layout"),
        )
        with patch("flyaway.runner.asyncio.sleep", new_callable=AsyncMock):
            state, reason = asyncio.run(Execution(self.store, job, provider, True).run())
        self.assertEqual((state, reason), ("partial", "Stopped after 2 consecutive failed searches"))
        self.assertEqual(provider.search.await_count, 2)
        counts, _ = coverage(self.store, job)
        self.assertEqual((counts["successful"], counts["failed"], counts["deferred"]), (0, 2, 2))
        self.assertIsNone(self.store.pause(provider.identifier))

    def test_promising_quote_is_rechecked_and_stays_partial_without_baggage(self):
        self.profile.search.max_rechecks = 1
        self.profile.search.max_requests = 2
        job = self.start()
        offer = sample(self.query)
        response = SearchResponse([offer], Outcome.RESULTS, raw=b"fixture")
        provider = FixtureProvider(response, response)
        execution = Execution(self.store, job, provider, True)
        with patch("flyaway.runner.asyncio.sleep", new_callable=AsyncMock):
            state, reason = asyncio.run(execution.run())
        self.store.finish_job(job["id"], state, reason)
        self.assertEqual(provider.search.await_args_list[0].args[0], provider.search.await_args_list[1].args[0])
        report = results(self.store, self.store.job(job["id"]))
        self.assertEqual(report["coverage"]["verification_requests"], 1)
        self.assertEqual(report["coverage"]["verified_offers"], 0)
        offer_item = report["promising"][0]
        self.assertEqual(offer_item["verification"], "PARTIALLY_VERIFIED")
        self.assertEqual(offer_item["recheck"], "matched")
        self.assertIsNotNone(offer_item["last_verification_at"])

    def test_expired_profile_never_calls_provider(self):
        self.profile.date_through = utcnow().date() - timedelta(days=1)
        self.profile.date_from = self.profile.date_through
        job = self.start()
        provider = FixtureProvider()
        self.assertEqual(asyncio.run(Execution(self.store, job, provider, True).run())[0], "expired")
        self.assertEqual(provider.search.await_count, 0)

    def test_rest_job_report_history_and_raw_on_mocked_success(self):
        root = Path(self.temp.name)
        (root / "airports.csv").write_bytes((CONFIG / "airports.csv").read_bytes())
        self.profile.origins.countries = []
        self.profile.origins.include = ["XIY"]
        self.profile.destinations.countries = []
        self.profile.destinations.include = ["FRA"]
        self.profile.nearby_origins = []
        self.profile.hub_origins = []
        self.profile.major_destinations = ["FRA"]
        self.profile.date_through = self.profile.date_from
        (root / "profiles.json").write_text(self.config.model_dump_json())
        offer = sample(self.query)
        provider = FixtureProvider(SearchResponse([offer], Outcome.RESULTS, raw=b"fixture response"))
        with TestClient(create_app(root, root / "api.sqlite", provider)) as client:
            self.assertEqual(client.get("/health").json()["provider"], "mock")
            self.assertEqual(client.get("/profiles/default").json()["origins"], ["XIY"])
            job = client.post("/jobs", json={"max_requests": 1})
            self.assertEqual(job.status_code, 202)
            job_url = f"/jobs/{job.json()['id']}"
            for _ in range(50):
                report = client.get(f"{job_url}/result").json()
                if not report.get("provisional"):
                    break
                time.sleep(0.01)
            self.assertFalse(report.get("provisional"), report)
            self.assertEqual(report["coverage"]["coverage_percent"], 100)
            self.assertEqual(report["promising"][0]["verification"], "PARTIALLY_VERIFIED")
            reference = report["promising"][0]
            history = client.get(f"/itineraries/{reference['itinerary_id']}/history").json()
            self.assertEqual(history[0]["base_minor"], 31000)
            self.assertEqual(history[0]["verification_status"], Verification.PARTIALLY_VERIFIED)
            self.assertEqual(history[0]["search_query"]["currency"], "EUR")
            raw = client.get(f"/attempts/{reference['raw_attempt_id']}/raw")
            self.assertEqual(gzip.decompress(raw.content), b"fixture response")
            self.assertIsNotNone(client.get(f"{job_url}/queries").json()["items"][0]["last_success"])
            self.assertEqual(client.post(f"{job_url}/email/claim").json()["ids"], [])

    def test_targeted_job_searches_only_the_selected_pairs_and_dates(self):
        root = Path(self.temp.name)
        (root / "airports.csv").write_bytes((CONFIG / "airports.csv").read_bytes())
        self.profile.date_through = self.profile.date_from + timedelta(days=8)
        (root / "profiles.json").write_text(self.config.model_dump_json())
        queries = [self.query, make_query(self.profile.date_through, origin="CGO", destination="MUC")]
        targets = [
            query.model_dump(mode="json", include={"origin", "destination", "day"}) for query in queries
        ]
        provider = FixtureProvider(*(SearchResponse([sample(query)], Outcome.RESULTS) for query in queries))
        request = {"profile": self.profile_id, "targets": targets, "max_concurrent": 5, "min_interval_seconds": 0}
        with TestClient(create_app(root, root / "targeted.sqlite", provider)) as client:
            duplicate = client.post("/jobs/targeted", json={**request, "targets": [targets[0], targets[0]]})
            self.assertEqual(duplicate.status_code, 422)
            job = client.post("/jobs/targeted", json=request)
            self.assertEqual(job.status_code, 202, job.text)
            job_url = f"/jobs/{job.json()['id']}"
            for _ in range(50):
                report = client.get(f"{job_url}/result").json()
                if not report.get("provisional"):
                    break
                time.sleep(0.01)
            self.assertFalse(report.get("provisional"), report)
            self.assertEqual(report["coverage"]["planned"], 2)
            self.assertEqual(report["coverage"]["results"], 2)
            self.assertEqual([call.args[0] for call in provider.search.await_args_list], queries)
            progress = client.get(f"{job_url}/queries").json()
            self.assertEqual(progress["total"], 2)
            self.assertEqual([Query.model_validate(item["query"]) for item in progress["items"]], queries)

    def test_daily_catch_up_uses_local_day_and_ignores_limited_manual_jobs(self):
        root = Path(self.temp.name)
        (root / "airports.csv").write_bytes((CONFIG / "airports.csv").read_bytes())
        self.profile.origins.countries = []
        self.profile.origins.include = ["XIY"]
        self.profile.destinations.countries = []
        self.profile.destinations.include = ["FRA", "BER"]
        self.profile.nearby_origins = []
        self.profile.hub_origins = []
        self.profile.major_destinations = ["FRA", "BER"]
        self.profile.date_through = self.profile.date_from
        self.profile.search.max_requests = 2
        self.profile.search.min_interval_seconds = 0
        self.config.default_schedule.catch_up = True
        (root / "profiles.json").write_text(self.config.model_dump_json())
        provider = FixtureProvider(*(SearchResponse([], Outcome.EMPTY) for _ in range(7)))
        zone = ZoneInfo(self.config.default_schedule.timezone)
        now = utcnow().astimezone(zone).replace(hour=7, minute=50)
        payload = {"profile": self.profile_id}

        with (
            patch("flyaway.api.utcnow", side_effect=lambda: now.astimezone(UTC)),
            patch("flyaway.store.utcnow", side_effect=lambda: now.astimezone(UTC)),
            patch("flyaway.runner.utcnow", side_effect=lambda: now.astimezone(UTC)),
            TestClient(create_app(root, root / "catch-up.sqlite", provider)) as client,
        ):
            def wait_for_search(job_id):
                for _ in range(50):
                    report = client.get(f"/jobs/{job_id}/result").json()
                    if not report.get("provisional"):
                        return report
                    time.sleep(0.01)
                self.fail(f"Search {job_id} did not finish")

            def daily():
                response = client.post("/jobs/daily", json=payload)
                self.assertEqual(response.status_code, 202)
                return response.json()

            self.assertEqual(daily()["reuse_reason"], "not_due")
            now = now.replace(hour=21)
            limited = client.post("/jobs", json={**payload, "max_requests": 1}).json()
            self.assertEqual(wait_for_search(limited["id"])["coverage"]["attempted"], 1)

            today = daily()
            self.assertTrue(today["created"])
            self.assertEqual(wait_for_search(today["id"])["coverage"]["attempted"], 2)
            self.assertEqual(daily(), {"id": today["id"], "created": False, "reuse_reason": "already_ran_today"})

            now = (now + timedelta(days=1)).replace(hour=8)
            tomorrow = daily()
            self.assertTrue(tomorrow["created"])
            self.assertNotEqual(tomorrow["id"], today["id"])
            self.assertEqual(wait_for_search(tomorrow["id"])["coverage"]["attempted"], 2)

            now += timedelta(days=1)
            manual = client.post("/jobs", json=payload).json()
            self.assertEqual(wait_for_search(manual["id"])["coverage"]["attempted"], 2)
            self.assertEqual(daily()["id"], manual["id"])
            self.assertEqual(provider.search.await_count, 7)


if __name__ == "__main__":
    unittest.main()
