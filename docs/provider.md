# Fast Flights findings

Reviewed on 2026-12-10: [documentation](https://flights.aweird.me/docs/), [PyPI](https://pypi.org/project/fast-flights/3.1.0/), the [v3.1.0 release](https://github.com/AWeirdDev/flights/releases/tag/v3.1.0), tagged [query source](https://github.com/AWeirdDev/flights/blob/v3.1.0/fast_flights/querying.py), [fetcher](https://github.com/AWeirdDev/flights/blob/v3.1.0/fast_flights/fetcher.py), and [parser](https://github.com/AWeirdDev/flights/blob/v3.1.0/fast_flights/parser.py). Fast Flights **3.1.0** was the latest stable PyPI/GitHub release reviewed; it adds query filters and fixes date/time tuple handling. Its wheel imports `typing_extensions` without declaring it, so FlyAway pins it explicitly.

| Capability | What 3.1.0 exposes / what FlyAway uses |
|---|---|
| One-way, cabin, passenger counts | `create_query(trip="one-way", ...)`, one `FlightQuery`, economy or other supported cabin and 1–9 adults in FlyAway. The app does not expose infants; see open [#117](https://github.com/AWeirdDev/flights/issues/117) about the passenger enum. |
| Grouped airports, flexible date ranges | No supported search of one leg with a list of origins/destinations or a date range. Multiple `FlightQuery` objects describe separate legs of a trip. FlyAway issues individual combinations. |
| Currency and region | `currency` emits `curr`, `language` emits `hl`. There is no market/point-of-sale option in this version. The public result type lacks a currency code; FlyAway reads it only when identified in the per-quote token, checked against the public sample from [#101](https://github.com/AWeirdDev/flights/issues/101). A missing or unreadable token leaves the currency unknown. A foreign-currency price never gets compared with the configured budget. |
| Airline names, segments, departure and arrival | The parser exposes names, airport pairs, local dates/times, aircraft type and segment duration. FlyAway also preserves segment identifiers, local schedule, total itinerary duration and layover airports/minutes when those fields fit the raw response shape. Time-zone offsets are not exposed by the package; normalized times have no inferred offset. |
| Flight numbers and raw response | The public `Flights`/`SingleFlight` structures omit flight numbers, the itinerary-level duration and layovers. The upstream parser reads only the other-flights block; the public sample in [#101](https://github.com/AWeirdDev/flights/issues/101) shows both blocks. FlyAway builds the search using Fast Flights and uses a small parser for both blocks and known fields. It treats missing facts as unknown and unknown response layouts as invalid. Whether the current live layout still matches those fields could not be established. |
| Baggage | `carry_on_bags` and `checked_bags` are input filters for estimated fees; no checked weight, confirmed fare-specific allowance, or actual per-bag fees are exposed. The public sample has airline baggage-policy links, which don't establish a specific fare's entitlement. FlyAway leaves the baggage filters unset to retain displayed search fares and fallback offers, and reports checkout totals and baggage as unknown. |
| Link, booking, pagination | `Query.url()` documents Google's `tfs` search URL; FlyAway uses the same params with URL encoding. It is a reproducible **search link**, never a direct booking link. No confirmed seller, checkout URL, pagination cursor or stable result limit is exposed by the default transport. |

Relevant open reports include consent-page parse failures ([#102](https://github.com/AWeirdDev/flights/issues/102), [#108](https://github.com/AWeirdDev/flights/pull/108)), missed result groups ([#101](https://github.com/AWeirdDev/flights/issues/101)), reported fare/date correctness concerns ([#116](https://github.com/AWeirdDev/flights/issues/116)), and the older v2.2 remote fallback returning 401 ([#109](https://github.com/AWeirdDev/flights/issues/109)). FlyAway uses the v3.1.0 provider's normal HTTP client and search serializer, with explicit timeouts, status accounting, and redirects disabled. It doesn't call fallback services, replay consent cookies, or attempt to bypass access controls.

## Direct HTTP probes vs. deterministic tests

| Test | Result |
|---|---|
| LHR → JFK, 2027-01-07, one adult, EUR, from macOS | Direct HTTP probe using the generated link and an ordinary generic client reached Google's unsupported-browser page. Using the pinned provider's normal transport then returned **HTTP 302 to `consent.google.com`**. No offers or baggage data returned. |
| XIY → FRA, 2027-01-05, one adult, EUR, from the deployed OrbStack service | The existing n8n workflow started the live search, polled it, fetched its report and produced the Local Report. Google returned **HTTP 302 to `consent.google.com`** on the first request. The service persisted the request outcome and paused further searches. |
| Same installation after redeploy | The prior report was still available. A new n8n manual run completed during the persisted cooldown and sent **zero** provider requests. |
| Multiple airports/dates | Unsupported; no live grouped request was sent. |
| Live baggage and search links | The direct HTTP probes did not return fares. The serialized route/date/trip/currency were checked in an automated test. The browser pilot below reached the flight results, but checkout and baggage remain unverified. |
| Mocked success | The test suite checks parsing with synthetic HTML and a currency token from the upstream public sample, plus mocked end-to-end search, storage, rechecks, history and alert deduplication. No fixture fare is loaded into the deployed database. |

A same-route/day recheck compares complete segment fingerprints, price, duration and the actual baggage fields. A repeated quote can establish reproducibility without proving the fare is bookable or that baggage is included. `VERIFIED` requires a timely, matching recheck with confirmed baggage and a known total meeting the profile; Fast Flights cannot deliver that evidence. `PARTIALLY_VERIFIED` indicates a usable current itinerary and displayed price with remaining conditions. `UNVERIFIED` includes incomplete or no-longer-reproducible records. `INDICATIVE` marks stale or cached records. There is no historical-price fallback into a current search.

## Playwright pilot (2026-12-10)

The browser transport uses Fast Flights 3.1.0 to build the search for the stock `/travel/flights` entry point. The user made their own consent choice in a dedicated local Chrome profile. The headless browser reuses that profile and stops if consent or any restriction appears again. No Google account credentials were requested.

| Live test | Result |
|---|---|
| Visible, XIY → FRA on 2027-01-05 | 9 itineraries; 7 had EUR amounts; lowest displayed fare EUR 730. |
| Headless in new browser processes, same route/date | One response was unrecognized. Another returned 11 itineraries; 9 had EUR amounts; lowest displayed fare EUR 730. |
| n8n → OrbStack FastAPI → headless macOS browser bridge, XIY → FRA and XIY → MUC on 2027-01-05 | Both workflow runs completed and persisted their Google response. Both responses reported an upstream error (code 13), not an empty search. |
| Controlled comparison, XIY → FRA on 2027-01-05, EUR, same Chrome profile | Standalone headless Chrome at 02:52 UTC and an authenticated direct call to the macOS bridge from OrbStack at 02:53 UTC both returned code 13 with no fares. The second test did not use n8n. Neither showed a consent redirect or a challenge. No further automated searches were sent in this comparison. |
| Follow-up visible Chrome test, same route, date and profile, 02:57 UTC | Google showed no consent prompt. With no manual interaction, the search returned 9 itineraries; 7 had EUR amounts and the lowest displayed fare was EUR 730. |
| n8n → OrbStack FastAPI → visible, unattended macOS browser bridge, same XIY → FRA query, 03:00 UTC | Job `878151e18a67466688ef6afacf1ad33b` completed with 1/1 combinations searched and no errors. SQLite retained the response and all 9 itineraries, including 7 with EUR amounts. The lowest displayed fare was EUR 730 for 23h via PKX and AUH. None met the EUR 350 budget, and baggage and checkout prices remained unverified. |
| Visible, unattended Chrome, XIY → FRA on each date January 5–15, 2027, 03:10 UTC | Job `64cfd9905f104aa4b421fa3235d2bda2` successfully searched all 11 combinations at 20-second spacing. SQLite retained all 11 responses and 103 itineraries, 81 with usable EUR prices. The lowest displayed fare was EUR 444 on January 14 and January 15, both via Urumqi. The January 15 itinerary took 16h 45m. None of the usable EUR fares met the EUR 350 budget; baggage and checkout totals remained unknown. |
| First comprehensive batch, all configured airports and January 5–15, 2027, 03:25 UTC | Job `08bd176831de46d3ad91e04603553f48` attempted 12 of 109,934 combinations, with 8 valid searches and 67 stored itineraries. The four XIY → BER/HAM responses for January 5 and 6 had neither result blocks nor an explicit empty indication; they remain invalid, not confirmed empty. The lowest displayed price in this batch was EUR 693 for XIY → DUS on January 6. |

Code 13 matches [`INTERNAL` in the gRPC status-code list](https://grpc.io/docs/guides/status-codes/#full-list-of-status-codes). Google's retained Flights error responses have no explanatory message. The controlled comparison reproduced the error without n8n or the browser bridge; it did not identify Google's trigger. The pilot has no immediate retries and remains unpublished.

An App Management permission denial was attributed to the Homebrew `python3.13` process that launched Chrome. Chrome still loaded a Google Flights response. FlyAway doesn't request broad macOS permissions, and the denied permission should remain off.

## Browser timing experiment (2026-12-10)

Run `.venv/bin/python -m flyaway.browser_benchmark XIY FRA 2027-01-14 2027-01-15` to repeat the comparison. Two live queries launched a new visible Chrome window each time. The same two queries then reused one visible window. The benchmark waited at least 20 seconds after each completed lookup before starting the next one; those waits are excluded from these timings.

| Phase | New window | Reused window |
|---|---:|---:|
| Playwright startup | 0.34–0.36 s | Once per window |
| Chrome startup | 0.55–0.57 s | Once per window |
| Google navigation | 1.21–1.46 s | 0.60–1.19 s |
| Reading and parsing | 0.11–0.12 s | 0.11–0.12 s |
| Chrome shutdown | 0.08 s | Once per window |
| Total per lookup | 2.31–2.58 s | 0.72–1.30 s, excluding the shared startup/shutdown |

All four live lookups succeeded. The two-tab test used only simulated local responses: 1.24 seconds sequentially and 0.63 seconds in parallel. No Google lookups were run in parallel in that experiment, so it measured browser capability rather than upstream tolerance. With 20-second start spacing, the request rate is about 180 per hour regardless of window reuse at these response times.

### Sequential spacing pilot

On December 10, 2026, the same XIY → FRA queries for January 5, 10, 13, 14 and 15 were run once per stage in one visible, unattended Chrome window. The stages ran from slowest to fastest, with a 20-second wait between stages. There was never more than one live lookup in flight.

| Minimum start spacing | Usable / attempted | Five-query wall time | Average observed start gap |
|---|---:|---:|---:|
| 10 s | 5/5 | 41.09 s | 10.00 s |
| 5 s | 5/5 | 20.77 s | 5.00 s |
| 3 s | 5/5 | 12.75 s | 3.00 s |
| 2 s | 5/5 | 8.74 s | 2.00 s |
| 1 s | 5/5 | 4.65 s | 1.00 s |
| 0 s | 5/5 | 3.96 s | 0.81 s |

Itinerary counts, counts of usable EUR fares and the lowest prices (€730, €607, €607, €443 and €443 by departure date) agreed across all six stages. Chrome reported a positive network transfer size for all 30 main documents; this doesn't reveal whether Google served an internally cached result. Five consecutive queries at each speed on one route do not establish sustainable throughput for a broad search. No existing workflow settings were changed.

Reproduce the limited test with `.venv/bin/python -m flyaway.browser_benchmark XIY FRA 2027-01-05 2027-01-10 2027-01-13 2027-01-14 2027-01-15 --rate-test`.

### Parallel Chrome tabs

The bridge's `--headed --tabs 2` option reuses a single Chrome window and allocates an independent guarded tab to each active lookup. The FlyAway service still enforces the profile's per-job request budget and minimum start interval. The bridge reports `peak_in_flight` on its authenticated health endpoint. Its existing default remains one fresh browser window per lookup.

The live preflight (`71f2dbaad5b047d9988dd868a7765bca`) queried XIY → FRA on January 10–15, returned usable EUR quotes for all six dates, measured two simultaneous lookups, and took 6.18 seconds. The short preflight used 0.5-second start spacing; the larger January core and expansion profiles use two seconds.

The January 7–15 run attempted all 252 combinations: 72 of 108 core combinations and all 144 expansion combinations returned valid results. Four core routes had no usable result blocks on all nine dates (CGO → BER, DUS and MUC, and XIY → BER). These 36 responses remain invalid rather than confirmed empty. The two jobs saved 1,925 itineraries and two fares at or below EUR 350 with a duration under 40 hours: CAN → MUC for EUR 340 on January 14 and TFU → FRA for EUR 344 on January 15. Baggage and the checkout totals remained unverified. Run IDs: `00a7841ae3944f148794cfd9583bb1d5` (core) and `3eb65f77df1b4c1586307740c3425844` (expansion).

SQLite needed writable scratch space to sort the larger report. The resulting report error affected presentation only; the expansion report was recovered from the saved observations without sending more Google requests. Compose now provides a bounded temporary filesystem for SQLite's scratch files while keeping the container root read-only.
