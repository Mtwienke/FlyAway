import asyncio
import importlib.util
import unittest
from datetime import date
from unittest.mock import AsyncMock, Mock, patch

import httpx

from flyaway.browser_provider import BROWSER_RESULT, BrowserRequest, FastFlightsPlaywright
from flyaway.connectivity import check_google
from flyaway.models import Outcome, Query, SearchResponse

QUERY = Query(
    origin="XIY", destination="FRA", day=date(2027, 1, 5),
    adults=1, cabin="economy", currency="EUR", language="en",
)


class BrowserProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_preflight_is_a_google_connectivity_probe_not_a_flight_search(self):
        original_client = httpx.AsyncClient
        for status, expected in [(204, "online"), (200, "offline"), (503, "offline"), (429, "blocked")]:
            def handle(request):
                self.assertEqual(str(request.url), "https://www.google.com/generate_204")
                self.assertNotIn("authorization", request.headers)
                return httpx.Response(status, headers={"Retry-After": "1000"})

            with patch("flyaway.connectivity.httpx.AsyncClient",
                       return_value=original_client(transport=httpx.MockTransport(handle))):
                result = await check_google()
                self.assertEqual(result.status, expected)
                if status != 204:
                    self.assertEqual(result.retry_after, 1000)

    async def test_bridge_round_trip_preserves_outcome_and_response(self):
        source = SearchResponse([], Outcome.INVALID, b"<html>fixture</html>", "Unexpected layout")
        original_client = httpx.AsyncClient

        def handle(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.path, "/search")
            self.assertEqual(request.headers["Authorization"], "Bearer test-token")
            self.assertEqual(BrowserRequest.model_validate_json(request.content).query, QUERY)
            return httpx.Response(200, content=BROWSER_RESULT.dump_json(source))

        with patch(
            "flyaway.browser_provider.httpx.AsyncClient",
            return_value=original_client(transport=httpx.MockTransport(handle)),
        ):
            result = await FastFlightsPlaywright("http://bridge", "test-token").search(QUERY, 15)
        self.assertEqual(result, source)

    async def test_local_bridge_connect_failure_is_not_a_google_attempt(self):
        original_client = httpx.AsyncClient

        def handle(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("Bridge is unavailable", request=request)

        with patch(
            "flyaway.browser_provider.httpx.AsyncClient",
            return_value=original_client(transport=httpx.MockTransport(handle)),
        ):
            result = await FastFlightsPlaywright("http://bridge", "test-token").search(QUERY, 15)
        self.assertEqual(result.outcome, Outcome.FAILED)
        self.assertIs(result.request_sent, False)


@unittest.skipUnless(importlib.util.find_spec("playwright"), "optional Playwright dependencies are not installed")
class BrowserBridgeTests(unittest.TestCase):
    def test_browser_only_allows_stock_google_flights_navigation(self):
        from flyaway.browser import navigation_problem

        self.assertIsNone(navigation_problem("https://www.google.com/travel/flights?tfs=example"))
        for url in (
            "https://consent.google.com/m",
            "https://www.google.com/sorry/index",
            "https://www.google.com/travel/flights/search",
            "https://example.test/travel/flights",
        ):
            with self.subTest(url=url):
                self.assertIsNotNone(navigation_problem(url))

    def test_bridge_does_not_open_browser_for_unauthenticated_requests(self):
        from fastapi.testclient import TestClient

        from flyaway.browser_bridge import create_bridge

        body = BrowserRequest(query=QUERY, timeout=15).model_dump(mode="json")
        source = SearchResponse([], Outcome.BLOCKED, error="Google requires a consent choice")
        with patch("flyaway.browser_bridge.search", new_callable=AsyncMock, return_value=source) as search:
            with TestClient(create_bridge("test-token", headed=True)) as client:
                self.assertEqual(client.post("/search", json=body).status_code, 401)
                self.assertEqual(client.post("/connectivity").status_code, 401)
                search.assert_not_awaited()
                headers = {"Authorization": "Bearer test-token"}
                self.assertEqual(client.get("/health", headers=headers).json()["browser_mode"], "headed")
                response = client.post("/search", json=body, headers=headers)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(BROWSER_RESULT.validate_json(response.content), source)
                self.assertEqual(search.await_args.args[0], QUERY)
                self.assertEqual(search.await_args.kwargs, {"headed": True})


@unittest.skipUnless(importlib.util.find_spec("playwright"), "optional Playwright dependencies are not installed")
class BrowserPoolTests(unittest.IsolatedAsyncioTestCase):
    async def test_parallel_lookups_use_distinct_tabs(self):
        from flyaway.browser import BrowserWindow
        from flyaway.browser_bridge import BrowserPool

        windows = [BrowserWindow(Mock(), interactive=False) for _ in range(2)]
        pool = BrowserPool(windows)
        both_started = asyncio.Event()
        active = []

        async def lookup(window, query, deadline):
            active.append(window)
            if len(active) == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=1)
            return SearchResponse([], Outcome.EMPTY)

        request = BrowserRequest(query=QUERY, timeout=5)
        with patch("flyaway.browser_bridge.search_in_window", side_effect=lookup):
            results = await asyncio.gather(pool.lookup(request), pool.lookup(request))
        self.assertCountEqual(active, windows)
        self.assertEqual([result.outcome for result in results], [Outcome.EMPTY, Outcome.EMPTY])
        self.assertEqual(pool.peak, 2)

    async def test_blocked_tab_prevents_later_browser_requests(self):
        from flyaway.browser import BrowserWindow
        from flyaway.browser_bridge import BrowserPool

        pool = BrowserPool([BrowserWindow(Mock(), interactive=False)])
        request = BrowserRequest(query=QUERY, timeout=5)
        restricted = SearchResponse([], Outcome.BLOCKED, raw=b"fixture", error="HTTP 429", retry_after=60)
        with patch("flyaway.browser_bridge.search_in_window", new_callable=AsyncMock, return_value=restricted) as lookup:
            self.assertEqual(await pool.lookup(request), restricted)
            skipped = await pool.lookup(request)
        lookup.assert_awaited_once()
        self.assertEqual(skipped.outcome, Outcome.BLOCKED)
        self.assertIs(skipped.request_sent, False)
        self.assertIsNone(skipped.raw)
        self.assertEqual(skipped.retry_after, 60)
