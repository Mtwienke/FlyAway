import asyncio
import importlib.util
import unittest
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx

from flyaway.browser_provider import BROWSER_RESULT, BrowserRequest, FastFlightsPlaywright
from flyaway.connectivity import Connectivity, check_google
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

    def test_preflight_reports_lost_tabs_and_defers_until_repair_succeeds(self):
        from fastapi.testclient import TestClient
        from playwright.async_api import Error as BrowserError

        from flyaway.browser import BrowserWindow
        from flyaway.browser_bridge import create_bridge

        closed, fresh = Mock(), Mock()
        closed.context.is_closed.return_value = False
        closed.context.browser.is_connected.return_value = True
        fresh.context = closed.context
        closed.is_closed.return_value = True
        fresh.is_closed.return_value = False
        closed.context.new_page = AsyncMock(side_effect=[BrowserError("Unavailable"), fresh])
        browser = Mock()
        browser.__aenter__ = AsyncMock(return_value=BrowserWindow(closed, interactive=False))
        browser.__aexit__ = AsyncMock(return_value=False)
        with (
            patch("flyaway.browser_bridge.open_browser", return_value=browser),
            patch("flyaway.browser_bridge.guard_navigation", new_callable=AsyncMock) as guard,
            patch("flyaway.browser_bridge.check_google", return_value=Connectivity(status="online")) as probe,
            TestClient(create_bridge("test-token", tabs=1), headers={"Authorization": "Bearer test-token"}) as client,
        ):
            health = client.get("/health").json()
            self.assertEqual((health["status"], health["open_tabs"]), ("degraded", 0))
            closed.context.new_page.assert_not_awaited()
            self.assertEqual(client.post("/connectivity").json()["status"], "offline")
            probe.assert_not_awaited()
            self.assertEqual(client.post("/connectivity").json()["status"], "online")
            guard.assert_awaited_once()
            health = client.get("/health").json()
            self.assertEqual((health["status"], health["open_tabs"]), ("ok", 1))
            self.assertEqual(health["peak_in_flight"], 0)

    def test_preflight_reopens_same_profile_after_exit_and_cleans_up_failed_launch(self):
        from fastapi.testclient import TestClient
        from playwright.async_api import Error as BrowserError

        from flyaway.browser import BrowserWindow
        from flyaway.browser_bridge import create_bridge

        profile = Path("test-profile")
        contexts, closed, guarded = [], [], []

        @asynccontextmanager
        async def open_session(path, timeout, *, headed):
            self.assertEqual((path, headed), (profile, True))
            self.assertEqual(closed, contexts)  # Previous owner released its profile lock.
            context = Mock()
            context.is_closed.return_value = False
            context.browser.is_connected.return_value = True
            contexts.append(context)

            def page():
                tab = Mock(context=context, close=AsyncMock())
                tab.is_closed.return_value = False
                return tab

            context.new_page = AsyncMock(side_effect=page)
            try:
                yield BrowserWindow(page(), interactive=False)
            finally:
                closed.append(context)

        async def guard(window):
            guarded.append(window.page)
            if len(contexts) == 2:
                raise BrowserError("Guard setup failed")

        with (
            patch("flyaway.browser_bridge.open_browser", side_effect=open_session),
            patch("flyaway.browser_bridge.guard_navigation", side_effect=guard),
            patch("flyaway.browser_bridge.check_google", return_value=Connectivity(status="online")) as probe,
            patch("flyaway.browser_bridge.search_in_window", new_callable=AsyncMock) as lookup,
            TestClient(
                create_bridge("test-token", profile, headed=True, tabs=2),
                headers={"Authorization": "Bearer test-token"},
            ) as client,
        ):
            contexts[0].is_closed.return_value = True
            health = client.get("/health").json()
            self.assertEqual(
                (health["status"], health["browser_connected"], health["open_tabs"]), ("degraded", False, 0),
            )
            self.assertEqual(len(contexts), 1)
            response = client.post("/connectivity").json()
            self.assertEqual((response["status"], response["reason"]), ("offline", "Could not relaunch Chrome"))
            self.assertEqual(closed, contexts)
            guarded[1].close.assert_awaited_once()
            probe.assert_not_awaited()
            self.assertEqual(client.post("/connectivity").json()["status"], "online")
            health = client.get("/health").json()
            self.assertEqual((health["status"], health["browser_connected"], health["open_tabs"]), ("ok", True, 2))
            self.assertEqual(len(contexts), 3)
            self.assertEqual([tab.context for tab in guarded], contexts)
            lookup.assert_not_awaited()
        self.assertEqual(closed, contexts)


@unittest.skipUnless(importlib.util.find_spec("playwright"), "optional Playwright dependencies are not installed")
class BrowserPoolTests(unittest.IsolatedAsyncioTestCase):
    def page(self, *, closed=False):
        page = Mock(url="https://www.google.com/travel/flights/search", goto=AsyncMock(), close=AsyncMock())
        page.is_closed.return_value = closed
        page.context.is_closed.return_value = False
        page.context.browser.is_connected.return_value = True
        return page

    async def test_parallel_lookups_share_a_single_relaunch_when_browser_disconnects(self):
        from flyaway.browser import BrowserWindow
        from flyaway.browser_bridge import BrowserPool

        old = [BrowserWindow(self.page(closed=True), interactive=False) for _ in range(2)]
        for window in old:
            window.page.context.browser.is_connected.return_value = False
        fresh = [BrowserWindow(self.page(), interactive=False) for _ in range(2)]
        started, ready = asyncio.Event(), asyncio.Event()

        async def launch():
            started.set()
            await ready.wait()
            return fresh

        relaunch = AsyncMock(side_effect=launch)
        pool = BrowserPool(old, relaunch=relaunch)
        request = BrowserRequest(query=QUERY, timeout=5)
        with patch("flyaway.browser_bridge.search_in_window", return_value=SearchResponse([], Outcome.EMPTY)) as lookup:
            pending = asyncio.gather(pool.lookup(request), pool.lookup(request))
            await asyncio.wait_for(started.wait(), timeout=1)
            lookup.assert_not_awaited()
            ready.set()
            results = await pending
        relaunch.assert_awaited_once()
        self.assertCountEqual([c.args[0] for c in lookup.await_args_list], fresh)
        self.assertEqual([r.outcome for r in results], [Outcome.EMPTY, Outcome.EMPTY])

    async def test_disconnection_cannot_discard_restriction_from_active_search(self):
        from flyaway.browser import BrowserWindow
        from flyaway.browser_bridge import BrowserPool

        page = self.page()
        relaunch = AsyncMock()
        pool = BrowserPool([BrowserWindow(page, interactive=False)], relaunch=relaunch)
        started, finish = asyncio.Event(), asyncio.Event()

        async def lookup(*args):
            started.set()
            await finish.wait()
            return SearchResponse([], Outcome.BLOCKED, error="HTTP 429", retry_after=60)

        with patch("flyaway.browser_bridge.search_in_window", side_effect=lookup) as search:
            pending = asyncio.create_task(pool.lookup(BrowserRequest(query=QUERY, timeout=5)))
            await asyncio.wait_for(started.wait(), timeout=1)
            page.context.is_closed.return_value = True
            checking = asyncio.create_task(pool.prepare(2))
            await asyncio.sleep(0)
            self.assertFalse(checking.done())
            finish.set()
            self.assertEqual((await pending).outcome, Outcome.BLOCKED)
            problem = await checking
        self.assertEqual((problem.outcome, problem.retry_after, problem.request_sent), (Outcome.BLOCKED, 60, False))
        relaunch.assert_not_awaited()
        search.assert_awaited_once()

    async def test_profile_in_use_is_an_unsent_failure_and_can_recover(self):
        from flyaway.browser import BrowserUnavailable, BrowserWindow
        from flyaway.browser_bridge import BrowserPool

        page = self.page(closed=True)
        page.context.is_closed.return_value = True
        fresh = BrowserWindow(self.page(), interactive=False)
        relaunch = AsyncMock(side_effect=[BrowserUnavailable("In use"), [fresh]])
        pool = BrowserPool([BrowserWindow(page, interactive=False)], relaunch=relaunch)
        request = BrowserRequest(query=QUERY, timeout=5)
        with patch("flyaway.browser_bridge.search_in_window", return_value=SearchResponse([], Outcome.EMPTY)) as lookup:
            failed = await pool.lookup(request)
            self.assertEqual((failed.outcome, failed.request_sent), (Outcome.FAILED, False))
            lookup.assert_not_awaited()
            self.assertEqual((await pool.lookup(request)).outcome, Outcome.EMPTY)
            lookup.assert_awaited_once()

    async def test_timed_out_launch_releases_repair_lock_for_next_preflight(self):
        from flyaway.browser import BrowserWindow
        from flyaway.browser_bridge import BrowserPool

        page = self.page(closed=True)
        page.context.is_closed.return_value = True
        pool = BrowserPool([BrowserWindow(page, interactive=False)], relaunch=asyncio.Event().wait)
        problem = await pool.prepare(0.01)
        self.assertEqual((problem.outcome, problem.request_sent), (Outcome.FAILED, False))
        pool.relaunch = AsyncMock(return_value=[BrowserWindow(self.page(), interactive=False)])
        self.assertIsNone(await pool.prepare(1))
        self.assertTrue(pool.connected)

    async def test_old_url_of_closed_tab_is_not_a_google_redirect(self):
        from playwright.async_api import Error as BrowserError

        from flyaway.browser import BrowserWindow, search_in_window

        page = self.page(closed=True)
        window = BrowserWindow(page, interactive=False)
        deadline = asyncio.get_running_loop().time() + 5
        result = await search_in_window(window, QUERY, deadline)
        self.assertEqual(result.outcome, Outcome.FAILED)
        self.assertIs(result.request_sent, False)
        page.goto.assert_not_awaited()

        # A tab lost during navigation has ambiguous transmission, even if its
        # last URL happens to be outside the allowed entry point.
        page.is_closed.side_effect = [False, True]
        page.goto.side_effect = BrowserError("Target closed")
        result = await search_in_window(window, QUERY, deadline)
        self.assertEqual(result.outcome, Outcome.FAILED)
        self.assertIsNone(result.request_sent)

    async def test_closed_tab_repaired_once_and_guarded_before_use(self):
        from flyaway.browser import BrowserWindow
        from flyaway.browser_bridge import BrowserPool

        old, fresh = self.page(closed=True), self.page()
        old.context.new_page = AsyncMock(return_value=fresh)
        pool = BrowserPool([BrowserWindow(old, interactive=False)], relaunch=AsyncMock())

        async def lookup(window, query, deadline):
            guard.assert_awaited_once_with(window)
            self.assertIs(window.page, fresh)
            return SearchResponse([], Outcome.EMPTY)

        with (
            patch("flyaway.browser_bridge.guard_navigation", new_callable=AsyncMock) as guard,
            patch("flyaway.browser_bridge.search_in_window", side_effect=lookup),
        ):
            reply, problem = await asyncio.gather(pool.lookup(BrowserRequest(query=QUERY, timeout=5)), pool.prepare(2))
        self.assertEqual(reply.outcome, Outcome.EMPTY)
        self.assertIsNone(problem)
        old.context.new_page.assert_awaited_once()
        pool.relaunch.assert_not_awaited()

    async def test_failed_guard_never_exposes_unguarded_tab_or_latches_restriction(self):
        from playwright.async_api import Error as BrowserError

        from flyaway.browser import BrowserWindow
        from flyaway.browser_bridge import BrowserPool

        old, fresh = self.page(closed=True), self.page()
        old.context.new_page = AsyncMock(return_value=fresh)
        pool = BrowserPool([BrowserWindow(old, interactive=False)], relaunch=AsyncMock())
        with (
            patch("flyaway.browser_bridge.guard_navigation", side_effect=BrowserError("Disconnected")),
            patch("flyaway.browser_bridge.search_in_window", new_callable=AsyncMock) as lookup,
        ):
            result = await pool.lookup(BrowserRequest(query=QUERY, timeout=5))
        lookup.assert_not_awaited()
        fresh.close.assert_awaited_once()
        self.assertEqual(result.outcome, Outcome.FAILED)
        self.assertIs(result.request_sent, False)
        self.assertIsNone(pool.restriction)
        self.assertIs(pool.windows[0].page, old)

    async def test_real_navigation_rejection_survives_tab_closure(self):
        from flyaway.browser import BrowserWindow
        from flyaway.browser_bridge import BrowserPool

        page = self.page(closed=True)
        page.context.is_closed.return_value = True
        denied = BrowserWindow(page, interactive=False, rejected="Google returned an access challenge")
        pool = BrowserPool([denied], relaunch=AsyncMock())
        result = await pool.prepare(2)
        self.assertEqual(result.outcome, Outcome.BLOCKED)
        self.assertIs(result.request_sent, False)
        page.context.new_page.assert_not_called()
        pool.relaunch.assert_not_awaited()

    async def test_parallel_lookups_use_distinct_tabs(self):
        from flyaway.browser import BrowserWindow
        from flyaway.browser_bridge import BrowserPool

        windows = [BrowserWindow(self.page(), interactive=False) for _ in range(2)]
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

        pool = BrowserPool([BrowserWindow(self.page(), interactive=False)])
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
