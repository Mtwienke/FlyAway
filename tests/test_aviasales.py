import json
import unittest
from datetime import UTC, date, datetime

import httpx

from flyaway.aviasales import Aviasales, Options
from flyaway.config import ProviderConfig, load_config
from flyaway.models import Outcome, Query, SearchResponse, Verification
from flyaway.providers import Capability, Permission, Policy, Registration, Registry
from flyaway.search import assess
from test_flyaway import CONFIG


def query(**changes):
    return Query(origin="CAN", destination="MUC", day=date(2027, 1, 14), adults=1,
                 cabin="economy", currency="EUR", language="en", market="us",
                 method="prices_for_dates").model_copy(update=changes)


def row(**values):
    return dict({"origin": "CAN", "destination": "MUC", "price": "310.10", "airline": "ZZ",
                 "flight_number": "123", "departure_at": "2027-01-14T01:00:00+08:00", "duration": 800,
                 "link": "/search/CAN1401MUC1?token=redacted", "found_at": "2026-12-10T12:00:00Z"}, **values)


def payload(*items, **kwargs):
    return json.dumps({"success": True, "data": list(items), "currency": "eur", **kwargs}).encode()


class ExampleProvider:
    identifier = "example"

    def get_provider_capabilities(self):
        return {"version": "fixture-1"}

    async def search(self, query, timeout):
        return SearchResponse([], Outcome.EMPTY, request_sent=False)


class DataTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.profile = load_config(CONFIG)[0].profiles["january-expansion"]
        self.adapter = Aviasales("placeholder")

    def test_registration_policy_and_capability(self):
        registry = Registry()
        entry = Registration(ExampleProvider(), frozenset({Capability.LIVE}), Policy(history=Permission.ALLOWED))
        registry.register(entry)
        with self.assertRaises(ValueError):
            registry.register(entry)
        with self.assertRaises(ValueError):
            entry.validate(self.profile, True)
        self.assertEqual(entry.validate(self.profile, False), [{}])
        registry.register(self.adapter.registration(ProviderConfig(enabled=True, limits={"per_minute": 999})))
        cached, = registry.supporting(Capability.CACHED)
        self.assertEqual(cached.limits.per_minute, 600)
        self.assertEqual(cached.validate(self.profile, True)[0]["market"], "us")
        for market in ("cn", "de"):
            with self.assertRaises(ValueError):
                Options(markets=[market])

    async def test_header_request_pagination_and_currency(self):
        calls = []

        def send(req):
            calls.append(req)
            return httpx.Response(200, content=payload(row()), headers={"X-Rate-Limit-Remaining": "599"})

        api = Aviasales("private-marker", {"markets": ["us", "ru"], "limit": 1, "pages": 2},
                        transport=httpx.MockTransport(send))
        result = await api.search(query(), 10)
        self.assertEqual(result.next_page, 2)
        self.assertEqual(result.rate_remaining, 599)
        self.assertEqual((await api.search(query(page=2, market="ru"), 10)).next_page, None)
        self.assertEqual(calls[0].headers["X-Access-Token"], "private-marker")
        self.assertEqual(str(calls[0].url).split("?")[0], "https://api.travelpayouts.com/aviasales/v3/prices_for_dates")
        self.assertEqual(dict(calls[0].url.params), dict(origin="CAN", destination="MUC", market="us",
                         departure_at="2027-01-14", currency="eur", one_way="true", direct="false",
                         sorting="price", unique="false", page="1", limit="1"))
        self.assertEqual(calls[1].url.params["market"], "ru")
        offer, = result.offers
        self.assertIsNone(result.raw)
        self.assertNotIn("token", offer.search_url)
        self.assertIsNone(offer.stops)
        self.assertEqual(offer.base_price.minor, 31010)
        self.assertEqual(offer.departure_day, query().day)
        self.assertEqual(offer.departure.astimezone(UTC).day, 13)
        self.assertEqual(offer.observed_at, datetime(2026, 12, 10, 12, tzinfo=UTC))
        self.assertIsNone(offer.arrival)
        assessment = assess(offer, self.profile, recheck="matched")
        self.assertEqual(assessment.verification, Verification.INDICATIVE)
        self.assertTrue(any("checked baggage" in text for text in assessment.unknown))

    def test_month_filter_grouped_and_return_requests(self):
        q = query(return_day=date(2027, 1, 20))
        self.assertEqual(self.adapter.parameters(q)["one_way"], "false")
        self.assertEqual(self.adapter.parameters(q)["return_at"], "2027-01-20")
        result = self.adapter.parse(payload(row(return_at="2027-01-20T15:00:00+01:00", return_transfers=1)), q)
        self.assertEqual(result.offers[0].onward[0].stops, 1)
        q = query(method="grouped_prices", through=date(2027, 1, 15))
        adapter = Aviasales("placeholder", {"method": "grouped_prices", "monthly": True})
        params = adapter.parameters(q)
        self.assertEqual(params["group_by"], "departure_at")
        self.assertEqual(params["departure_at"], "2027-01")
        self.assertNotIn("one_way", params)
        body = payload(data={"2027-01-14": row(), "2027-01-01": row(departure_at="2027-01-01T10:00:00Z")})
        self.assertEqual(len(adapter.parse(body, q).offers), 1)

    def test_missing_currency_mismatch_and_invalid_payloads(self):
        for body in (b"{", payload(row(), currency=None), payload(row(currency="cny")), payload(row(), currency="rub"),
                     payload(row(price="NaN")), payload(row(departure_at="2027-01-14")), payload(row(origin="FRA")),
                     payload(row(duration=-1)), payload(None), payload(row(expires_at="yesterday"))):
            with self.subTest(body=body):
                self.assertEqual(self.adapter.parse(body, query()).outcome, Outcome.INVALID)
        self.assertEqual(self.adapter.parse(payload(), query()).outcome, Outcome.EMPTY)
        self.assertEqual(self.adapter.parse(payload(success=False), query()).outcome, Outcome.FAILED)

    async def test_auth_throttling_timeouts_and_no_raw_or_credential_leak(self):
        self.assertFalse((await Aviasales(None).search(query(), 1)).request_sent)
        for status in (401, 403, 429, 503):
            adapter = Aviasales("private-marker", transport=httpx.MockTransport(
                lambda req: httpx.Response(status, content=b"private-marker", headers={"Retry-After": "123"})))
            response = await adapter.search(query(), 1)
            self.assertNotIn("private-marker", repr(response))
            self.assertEqual(response.retry_after, 123)
            self.assertEqual(response.outcome, Outcome.FAILED if status == 503 else Outcome.BLOCKED)

        def timeout(req):
            raise httpx.ReadTimeout("private-marker")

        self.adapter.transport = httpx.MockTransport(timeout)
        result = await self.adapter.search(query(), 1)
        self.assertTrue(result.retryable)
        self.assertNotIn("private-marker", repr(result))
