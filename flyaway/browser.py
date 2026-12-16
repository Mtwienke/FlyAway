"""Use a dedicated Chrome profile and a human-operated consent screen."""
import argparse
import asyncio
import fcntl
import json
import os
import sys
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from time import perf_counter
from typing import AsyncIterator, Iterator
from urllib.parse import urlencode, urlsplit

from fast_flights.fetcher import URL as STOCK_URL
from playwright.async_api import Error as BrowserError
from playwright.async_api import TimeoutError as BrowserTimeout
from playwright.async_api import Page, async_playwright

from .fast_flights_provider import FastFlights, parse_response, retry_after_seconds
from .models import Outcome, Query, SearchResponse

DEFAULT_PROFILE = Path(__file__).resolve().parents[1] / "data" / "chrome-profile"
RESTRICTIONS = {401, 403, 429, 451}


class BrowserUnavailable(Exception):
    pass


@dataclass
class BrowserWindow:
    page: Page
    interactive: bool
    rejected: str | None = None


@contextmanager
def measure(timings: dict[str, float] | None, phase: str) -> Iterator[None]:
    started = perf_counter()
    try:
        yield
    finally:
        if timings is not None:
            timings[phase] = perf_counter() - started


def navigation_problem(url: str) -> str | None:
    target = urlsplit(url)
    if target.hostname == "consent.google.com":
        return "Google requires a consent choice in the visible browser"
    if target.path.startswith("/sorry"):
        return "Google returned an access challenge"
    if target.path.startswith("/travel/flights/unsupported"):
        return "Google does not support this browser session"
    # The stock entry point is public. Do not follow automated navigations to
    # /travel/flights/search (disallowed in Google's robots.txt) or other endpoints.
    if target.scheme != "https" or target.hostname != "www.google.com" or target.path != "/travel/flights":
        return "Google navigated away from the allowed Flights entry point"
    return None


@asynccontextmanager
async def open_browser(
    profile: Path, timeout: float, *, visible: bool = False, headed: bool = False,
    timings: dict[str, float] | None = None,
) -> AsyncIterator[BrowserWindow]:
    profile.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    profile.mkdir(mode=0o700, exist_ok=True)
    with profile.with_suffix(".lock").open("a") as lockfile:
        try:
            fcntl.flock(lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise BrowserUnavailable("Dedicated Chrome profile is in use") from error
        driver_start = perf_counter()
        async with async_playwright() as playwright:
            if timings is not None:
                timings["playwright_startup"] = perf_counter() - driver_start
            try:
                with measure(timings, "chrome_startup"):
                    context = await playwright.chromium.launch_persistent_context(
                        profile, channel="chrome", headless=not (visible or headed), chromium_sandbox=True,
                        service_workers="block", accept_downloads=False, timeout=min(20, timeout) * 1000,
                    )
            except BrowserError as error:
                raise BrowserUnavailable("Chrome could not open the dedicated profile") from error
            try:
                with measure(timings, "browser_setup"):
                    page = context.pages[0] if context.pages else await context.new_page()
                    window = BrowserWindow(page, interactive=visible)
                    if not visible:
                        await guard_navigation(window)
                yield window
            finally:
                with measure(timings, "chrome_shutdown"):
                    await context.close()


async def guard_navigation(window: BrowserWindow) -> None:
    session = await window.page.context.new_cdp_session(window.page)
    frame = await session.send("Page.getFrameTree")
    main_frame = frame["frameTree"]["frame"]["id"]

    async def guard(event: dict) -> None:
        request_id = event["requestId"]
        reason = navigation_problem(event["request"]["url"]) if event["frameId"] == main_frame else None
        with suppress(BrowserError):
            if reason:
                window.rejected = reason
                await session.send("Fetch.failRequest", {"requestId": request_id, "errorReason": "BlockedByClient"})
            else:
                await session.send("Fetch.continueRequest", {"requestId": request_id})

    # Intercept document redirects too; Playwright route handlers may only run
    # for the initial URL of a redirect chain. Keep the guard across searches.
    session.on("Fetch.requestPaused", guard)
    await session.send("Fetch.enable", {"patterns": [{"resourceType": "Document", "requestStage": "Request"}]})


async def search_in_window(
    window: BrowserWindow, query: Query, deadline: float, *, timings: dict[str, float] | None = None,
) -> SearchResponse:
    if window.rejected:
        return SearchResponse([], Outcome.BLOCKED, error=window.rejected, request_sent=False)
    page = window.page
    if page.is_closed():
        return SearchResponse([], Outcome.FAILED, error="Chrome tab is closed", request_sent=False)
    app = FastFlights()
    url = f"{STOCK_URL}?{urlencode(app.build_query(query).params())}"
    try:
        async with asyncio.timeout_at(deadline):
            with measure(timings, "google_navigation"):
                response = await page.goto(url, wait_until="domcontentloaded")
                if window.interactive and urlsplit(page.url).hostname == "consent.google.com":
                    print("Chrome is waiting for your consent choice. Use the FlyAway Chrome window.", file=sys.stderr, flush=True)
                    await page.wait_for_url(
                        lambda current: urlsplit(current).hostname != "consent.google.com",
                        wait_until="domcontentloaded", timeout=0,
                    )
            if response and response.status in RESTRICTIONS:
                return SearchResponse(
                    [], Outcome.BLOCKED, error=f"Google returned HTTP {response.status}",
                    retry_after=retry_after_seconds(response.headers.get("retry-after")),
                )
            if problem := window.rejected or navigation_problem(page.url):
                return SearchResponse([], Outcome.BLOCKED, error=problem)
            with measure(timings, "read_and_parse"):
                link = app.generate_search_link(query)
                result = await read_result(page, query, link)
            if problem := window.rejected or navigation_problem(page.url):
                return SearchResponse([], Outcome.BLOCKED, error=problem)
            return result
    except (BrowserError, TimeoutError):
        # A closed Playwright page retains its *previous* URL. Only an actual
        # guard rejection is evidence of a redirect after the tab disappears.
        local_error = page.is_closed() or page.url == "about:blank" or page.url.startswith("chrome-error://")
        if problem := window.rejected or (None if local_error else navigation_problem(page.url)):
            return SearchResponse([], Outcome.BLOCKED, error=problem)
        return SearchResponse([], Outcome.FAILED, error="Browser navigation did not finish", request_sent=None)


async def read_result(page: Page, query: Query, link: str) -> SearchResponse:
    result = parse_response((await page.content()).encode(), query, link)
    if result.outcome != Outcome.INVALID:
        return result
    # The document can replace its initial result script during rendering.
    # Give it a moment without making another request.
    read_script = r"() => document.querySelector('script.ds\\:1')?.textContent ?? null"
    previous = await page.evaluate(read_script)
    try:
        await page.wait_for_function(
            f"previous => {{ const current = ({read_script})(); return current && current !== previous; }}",
            arg=previous, timeout=3000,
        )
    except BrowserTimeout:
        return result
    if problem := navigation_problem(page.url):
        return SearchResponse([], Outcome.BLOCKED, error=problem)
    return parse_response((await page.content()).encode(), query, link)


async def search(
    query: Query, profile: Path, timeout: float, *, visible: bool = False, headed: bool = False,
    timings: dict[str, float] | None = None,
) -> SearchResponse:
    deadline = asyncio.get_running_loop().time() + timeout
    try:
        async with open_browser(profile, timeout, visible=visible, headed=headed, timings=timings) as window:
            return await search_in_window(window, query, deadline, timings=timings)
    except BrowserUnavailable as error:
        return SearchResponse([], Outcome.FAILED, error=str(error), request_sent=False)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run a one-search FlyAway browser pilot")
    parser.add_argument("origin")
    parser.add_argument("destination")
    parser.add_argument("day", type=date.fromisoformat)
    parser.add_argument("--visible", action="store_true", help="Let the user make any consent choice in Chrome")
    parser.add_argument("--save-html", action="store_true", help="Save the result body privately in data/browser-result.html")
    args = parser.parse_args()
    query = Query(
        origin=args.origin, destination=args.destination, day=args.day,
        adults=1, cabin="economy", currency="EUR", language="en",
    )
    result = asyncio.run(search(query, DEFAULT_PROFILE, 480 if args.visible else 30, visible=args.visible))
    if args.save_html and result.raw is not None:
        target = DEFAULT_PROFILE.parent / "browser-result.html"
        with os.fdopen(os.open(target, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600), "wb") as file:
            file.write(result.raw)
    fares = [offer.base_price.minor for offer in result.offers if offer.base_price and offer.base_price.currency == "EUR"]
    print(json.dumps({
        "state": result.outcome, "reason": result.error, "offers": len(result.offers),
        "offers_priced_in_eur": len(fares), "lowest_displayed_fare_eur_minor": min(fares, default=None),
        "sample": [{
            "departure": str(item.departure) if item.departure else None,
            "duration_minutes": item.duration_minutes,
            "displayed_price": item.base_price.text() if item.base_price else None,
            "airlines": item.airlines,
        } for item in result.offers[:2]],
    }, ensure_ascii=False))
    if result.outcome not in {Outcome.RESULTS, Outcome.EMPTY}:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
