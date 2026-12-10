"""Time a small set of paced Google searches and an offline two-tab test."""
import argparse
import asyncio
import json
from contextlib import suppress
from datetime import date
from statistics import median
from time import perf_counter

from playwright.async_api import Error as BrowserError
from playwright.async_api import Page, Route

from .browser import DEFAULT_PROFILE, BrowserUnavailable, open_browser, search, search_in_window
from .models import Outcome, Query, SearchResponse

INTERVAL_SECONDS = 20
LOOKUP_TIMEOUT = 30
RATE_TEST_INTERVALS = (10, 5, 3, 2, 1, 0)


def emit(record: dict) -> None:
    print(json.dumps(record), flush=True)


def rounded(timings: dict[str, float]) -> dict[str, float]:
    return {phase: round(duration, 3) for phase, duration in timings.items()}


def describe_lookup(query: Query, result: SearchResponse, timings: dict[str, float], elapsed: float) -> dict:
    fares = [
        offer.base_price.minor for offer in result.offers
        if offer.base_price and offer.base_price.currency == query.currency
    ]
    return {
        "day": str(query.day), "outcome": result.outcome, "reason": result.error,
        "itineraries": len(result.offers), "prices_in_eur": len(fares),
        "lowest_eur_minor": min(fares, default=None), "elapsed_seconds": round(elapsed, 3),
        "phase_seconds": rounded(timings),
    }


async def benchmark_tabs(page: Page) -> None:
    first = await page.context.new_page()
    second = await page.context.new_page()
    url = "https://flyaway-benchmark.invalid/fixture"
    active = peak = 0

    async def fixture(route: Route) -> None:
        nonlocal active, peak
        active += 1
        peak = max(active, peak)
        try:
            await asyncio.sleep(0.6)
            await route.fulfill(content_type="text/html", body="<title>FlyAway timing fixture</title>")
        finally:
            active -= 1

    try:
        for tab in (first, second):
            await tab.route("https://flyaway-benchmark.invalid/**", fixture)
        start = perf_counter()
        await first.goto(url)
        await second.goto(url)
        serial = perf_counter() - start

        peak = 0
        start = perf_counter()
        await asyncio.gather(first.goto(url), second.goto(url))
        parallel = perf_counter() - start
        emit({
            "type": "offline_two_tab_fixture", "serial_seconds": round(serial, 3),
            "parallel_seconds": round(parallel, 3), "peak_parallel_requests": peak,
        })
    finally:
        await first.close()
        await second.close()


async def benchmark(queries: list[Query]) -> None:
    loop = asyncio.get_running_loop()
    next_start = 0.0
    failure_streak = 0

    def finish(mode: str, query: Query, result: SearchResponse, timings: dict[str, float], started: float) -> bool:
        nonlocal next_start, failure_streak
        elapsed = perf_counter() - started
        next_start = loop.time() + INTERVAL_SECONDS
        successful = result.outcome in {Outcome.RESULTS, Outcome.EMPTY}
        failure_streak = 0 if successful else failure_streak + 1
        emit({
            "type": "live_lookup", "mode": mode, **describe_lookup(query, result, timings, elapsed),
        })
        return result.outcome != Outcome.BLOCKED and result.request_sent is not False and failure_streak < 2

    for query in queries:
        await asyncio.sleep(max(0, next_start - loop.time()))
        timings: dict[str, float] = {}
        started = perf_counter()
        result = await search(query, DEFAULT_PROFILE, LOOKUP_TIMEOUT, headed=True, timings=timings)
        if not finish("new_window", query, result, timings, started):
            return

    session_timings: dict[str, float] = {}
    async with open_browser(DEFAULT_PROFILE, LOOKUP_TIMEOUT, headed=True, timings=session_timings) as window:
        for query in queries:
            await asyncio.sleep(max(0, next_start - loop.time()))
            timings = {}
            started = perf_counter()
            result = await search_in_window(window, query, loop.time() + LOOKUP_TIMEOUT, timings=timings)
            if not finish("reused_window", query, result, timings, started):
                return
        await benchmark_tabs(window.page)
    emit({"type": "shared_window_lifecycle", "phase_seconds": rounded(session_timings)})


async def benchmark_rate(queries: list[Query]) -> None:
    loop = asyncio.get_running_loop()
    session_timings: dict[str, float] = {}
    stop_reason = None
    consecutive_failures = 0
    async with open_browser(DEFAULT_PROFILE, LOOKUP_TIMEOUT, headed=True, timings=session_timings) as window:
        for interval in RATE_TEST_INTERVALS:
            starts: list[float] = []
            durations: list[float] = []
            usable = failures = priced = 0
            for query in queries:
                if starts:
                    await asyncio.sleep(max(0, starts[-1] + interval - loop.time()))
                started = loop.time()
                starts.append(started)
                timings: dict[str, float] = {}
                result = await search_in_window(window, query, started + LOOKUP_TIMEOUT, timings=timings)
                durations.append(loop.time() - started)
                row = describe_lookup(query, result, timings, durations[-1])
                if result.raw is not None:
                    with suppress(BrowserError, TimeoutError):
                        async with asyncio.timeout(1):
                            row["document_transfer_bytes"] = await window.page.evaluate(
                                "() => performance.getEntriesByType('navigation')[0]?.transferSize"
                            )
                emit({"type": "rate_lookup", "min_interval_seconds": interval, **row})
                successful = result.outcome in {Outcome.RESULTS, Outcome.EMPTY}
                usable += successful
                priced += bool(row["prices_in_eur"])
                failures += not successful
                consecutive_failures = 0 if successful else consecutive_failures + 1
                if result.outcome == Outcome.BLOCKED or result.request_sent is False:
                    stop_reason = result.error or str(result.outcome)
                elif consecutive_failures >= 2:
                    stop_reason = "Two consecutive unsuccessful searches"
                if stop_reason:
                    break

            elapsed = starts[-1] + durations[-1] - starts[0]
            avg_spacing = (starts[-1] - starts[0]) / (len(starts) - 1) if len(starts) > 1 else None
            if failures >= 2 and not stop_reason:
                stop_reason = "Two unsuccessful searches in this batch"
            emit({
                "type": "rate_batch", "min_interval_seconds": interval, "attempted": len(starts),
                "usable": usable, "with_eur_prices": priced, "failed": failures,
                "elapsed_seconds": round(elapsed, 3), "median_lookup_seconds": round(median(durations), 3),
                "mean_start_spacing_seconds": round(avg_spacing, 3) if avg_spacing is not None else None,
                "stop_reason": stop_reason,
            })
            if stop_reason:
                break
            if interval:
                await asyncio.sleep(INTERVAL_SECONDS)
    emit({"type": "shared_window_lifecycle", "phase_seconds": rounded(session_timings)})


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("origin")
    parser.add_argument("destination")
    parser.add_argument("dates", nargs="+", type=date.fromisoformat)
    parser.add_argument("--rate-test", action="store_true", help="Repeat five dates at 10, 5, 3, 2, 1 and 0 second spacing")
    args = parser.parse_args()
    count = 5 if args.rate_test else 2
    if len(args.dates) != count or len(set(args.dates)) != count:
        parser.error(f"provide {count} distinct departure dates")
    queries = [
        Query(origin=args.origin, destination=args.destination, day=day,
              adults=1, cabin="economy", currency="EUR", language="en")
        for day in args.dates
    ]
    try:
        asyncio.run(benchmark_rate(queries) if args.rate_test else benchmark(queries))
    except BrowserUnavailable as error:
        raise SystemExit(str(error)) from error


if __name__ == "__main__":
    main()
