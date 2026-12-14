# Flight monitoring: evidence and evaluation

**Decision: keep adaptive execution off by default.** The heuristic missed the cheapest observed Expansion fare in the [chronological replay](#chronological-replay). The December 10–13 historical sample, the December 14 operational run and the planned provider trial are different sources of evidence.

## Operational results · December 14, 2026

- The v2 backup, migration rehearsal and pre-deployment source agreed across all 11 original tables. After the production v3 migration and configuration sync, all 9,405 observations, 2,181 attempts, 1,232 queries and their timestamps matched the backup. Only the current profile configuration changed among the original tables.
- A run stopped after four bad responses in Core. A targeted recovery searched the other 104 Core combinations. Across both profiles, **252 attempted = 215 valid + 34 invalid + 3 failed**. The lowest observed displayed fares were €416 in Core and €343 in Expansion. Neither included a confirmed baggage allowance or checkout total.
- The new connectivity path checks reachability before a live job and after a streak of bad responses. It continues on reachable routes and defers the remaining plan for 15 minutes when disconnected. The [tests](../tests/test_monitoring.py) cover an outage during a run, an overnight delay and a restart.
- A later **v3 → v4 rehearsal on a copy** preserved the ordered row digests of all 15 existing tables, including **9,980 observations, 2,285 attempts and 1,232 queries**. The only new table was the empty report outbox. The three production workflow exports were published on an isolated n8n 3.5.4 instance. Its manual path ran two synthetic jobs and the scheduled path ran four; both recorded local delivery. The [demo](demo.md) separately exercises actual SMTP against Mailpit. These are isolated checks, not a production v4 rollout.

## Dual-provider trial · December 15–28, 2026

**Status on December 14: armed, zero trial days observed.** The [daily plan](multi-provider.md#daily-evaluation) retains 252 scheduled live slots, adds 56 cached lookups and records four shadow plans at 08:00 Shanghai time. On December 29 the schedule switches back to live searches alone. The following commands read existing reports; they do not submit jobs. Use a fresh private output directory and the project's Python environment.

```sh
mkdir -p data
mkdir -m 700 data/trial-review
docker compose exec -T flyaway python -m flyaway.cli get /evaluation > data/trial-review/window.json
docker compose exec -T flyaway python -m flyaway.cli get /evaluation/results > data/trial-review/results.json
.venv/bin/python -m scripts.evaluation_summary \
  data/trial-review/window.json data/trial-review/results.json > data/trial-review/summary.md
```

For a rehearsal, use `docker compose -f compose.demo.yaml` in both export commands after a scenario. Its summary is labelled **SYNTHETIC DEMO**. It reflects the latest scenario per day. The [summarizer](../scripts/evaluation_summary.py) accepts the initial v3 trial exports and v4 batch reports.

- Check finished days and excluded days before comparing budgets. A missing profile/provider, unscored manual run or incomplete plan excludes that day from **all** shadow arms. The provider totals still include every recorded job on finished days. A missing job does not add a denominator.
- Compare hit counts, misses and unknown selections at equal observation dates. A hit is a route/date with an eligible displayed fare at or below target. An unknown is a selection without a valid answer. A day without two minima contributes no gap, not a zero. The reported gap is relative to the **observed** live minimum.
- Compare cached and live coverage in their own units. Review route/date/price agreement separately from itinerary corroboration. Inspect job-level reports for outages, market coverage, refresh holds and selection warnings. A cached match cannot establish bookability. Avoid publishing raw exports.
- The trial compares hypothetical smaller plans with the observations of the actual schedule. It does not measure hypothetical network latency or fares at another time. A short evaluation cannot demonstrate seasonal effects or general savings.

## Initial assessment

The December 13 assessment started from a single live transport with **27 tests passing**.

The existing service already had a provider protocol, parsed offers, minor-unit comparisons, query progress, rechecks, notifications and detailed attempt logs. A single injection served either Fast Flights 3.1.0 via direct HTTP or a macOS browser bridge, not two independent fare sources. The healthy Compose worker used a Docker volume, not the dashboard export. The n8n workflow starts `january-core` then `january-expansion` at 08:00 Asia/Shanghai with 15-minute catch-up checks. Local reports are default; optional SMTP delivery uses a claim/outcome flow. Analytics reads a filtered daily projection.

Limitations included a single provider binding, one-way identity, profile-wide suppression, no persistent financial/rate ledger, cascade deletion of old observation-bearing jobs and no shadow/replay evidence. The new [architecture](multi-provider.md) keeps the worker and normalized records, adds a policy-aware registry, separate provider jobs and atomic reservations, and separates fare comparison, scheduling and offline evaluation. Original query and itinerary keys are preserved.

## Database verification

Inspected the running v2 DB in read-only mode. Created a consistent SQLite online backup using a read-only volume mount in an isolated container, then performed upgrades only on copies. Local artifacts **outside Git**:

- `data/avia-audit/before.sqlite` — SHA-256 `48e2b6d1c5824e589f92503fb8e46904f3cfa0cc2cd8006a7cf6712e84a06c4e`
- `inventory-v2.json`, `rehearsal-v3.json` in that directory: full schema, counts and SHA-256 digests, including compressed-body hashes.
- `rehearsal.sqlite` — migrated copy; `history-v2.json` and `history-v3.json` are byte-identical.

Integrity and foreign key checks passed. All original table schemas, ordered rows and checksums matched; no timestamp substitution. Digest prefixes:

| Table | Before = after | SHA-256 prefix |
|---|---:|---|
| airports | 407 | `b4610f218705` |
| attempts | 2,033 | `07b48c2c2502` |
| baggage | 8,070 | `5e14b036f93c` |
| itineraries | 2,500 | `900951bd56c1` |
| jobs | 37 | `aeeaa04f43dd` |
| notifications | 15 | `5605ed717fa6` |
| observations | 8,070 | `13144984935e` |
| profiles | 7 | `0ceb7c39110b` |
| provider_pause | 1 | `ab729a0a0b8a` |
| queries | 1,232 | `c1a6a8ac76a7` |
| verifications | 0 | `e3b0c44298fc` |

All 1,232 query hashes and 8,070 offer-to-itinerary identities reproduced. All observed fares trace to `fast-flights-playwright` (live lookup transport, not proof of freshness or availability). v3 linked every observation and all 2,033 attempts. There was no prior cached provider or independent verification history. [Rehearsal and rollback](multi-provider.md#migration-and-rollback) must use a fresh backup at deployment; this snapshot is not the evolving production volume.

## Historical sample

```sh
.venv/bin/python -m flyaway.audit data/avia-audit/before.sqlite
.venv/bin/python -m flyaway.audit data/avia-audit/before.sqlite --inventory
```

Observations span Dec 10 03:00:47 to Dec 13 06:08:50 UTC, about 75 hours across four calendar dates. The database records executions and attempted lookups **including failures**, not only matching or successful fares. It does not record every possible route or every fare for sale. A job can send zero requests.

- 37 jobs; all 2,033 recorded attempts were marked sent, all discovery (one direct, 2,032 browser). Daily UTC starts: 285, 966, 220, 562. Among 863 same-provider/request revisits across profiles the median gap was 23.44h, interquartile range 18.69–24.71h, minimum about 3 minutes. Targeted experiments and retries heavily affect these numbers.
- 919 result responses (45.2%), 960 invalid layouts, 153 failures, 1 block and **zero explicit empty responses**. The latter three error classes together account for 54.8%. They cannot establish unavailability. Attempts covered 270 distinct airport pairs, 11 departure dates and 1,170 provider queries ignoring profile. Only 24 routes had comparable prices. The much broader configured search space includes unsearched combinations.
- 8,070 observations, 2,500 stable itinerary IDs. All 8,070 upstream quote IDs differed. The reproducible proxy combining itinerary, displayed and total amounts, currency, seller, cabin, passenger count, family and reported baggage yielded **5,861** distinct quotes; 2,209 observations repeated a proxy across responses. No duplicate proxies within a response. These are not verified distinct retail products.
- 845 observations had no normalized base price. The comparable subset was 7,052 EUR one-adult economy one-way displayed fares on valid discovery responses, duration ≤40h, or 3.47 comparable rows per confirmed call. Min / Q1 / median / Q3 / max: **€340 / €679 / €913 / €1,322 / €9,469**; median absolute deviation €292. Route medians ranged from €704 PVG–BER to €1,325 TFU–DUS. The full command reports route distributions and outcomes, including null prices.
- Eight displayed rows were ≤€350. The cheapest combinations were CAN–MUC Jan 14 (€340), TFU–FRA Jan 15 (€344), TFU–FRA Jan 14 (€361) and PVG–FRA Jan 15 (€384). Baggage and total checkout costs were unknown. A high **observed** price is evidence about the sampled offers only.
- Among 697 adjacent successful responses for the same provider and query, the comparable minimum changed 472 times (67.7%). Median absolute change €1, Q3 €10, maximum €687. There were 675 additions across 407 pairs and 704 absences across 429 pairs. Absence from the next response does not imply sale or cancellation. These are changes in displayed sets and minima, not a price trajectory for a single product.

The sample is selected by prior priorities, experiment scope, successful parsing, currency recognition and collection time. It does not support weekly patterns, seasonality or reliable forecasting. Unsearched, failed, missing cache coverage, and expensive observations are different states.

## Integration check

After fixture tests, exactly **5 external fare API requests** were sent by this work: header-authenticated Aviasales Data API v3 `prices_for_dates`, January 2027, one-way, `direct=false`, `unique=false`, `sorting=price`, `limit=5`, `page=1`, `currency=eur`. HTTP success with explicit `eur` envelope on every request. No response body or credential was written to the project. Official documentation retrievals are separate from fare requests. There were **0** new Google/Fast Flights probes, Flights Search API calls or external test notifications.

| Search | Requested market | Rows returned | Normalized in scope |
|---|---|---:|---:|
| PEK → FRA | ru | 1 | 1 |
| PEK → FRA | us | 1 | 1 |
| FRA → PEK | ru | 2 | 1 |
| FRA → MUC | ru | 1 | 1 |
| MAD → BCN | us | 5 | 5 |

Both audiences supplied some international indications. There was limited European domestic evidence in both, on different routes. The reverse route was tested only in `ru`. No inference about the best market, all dates, comparative prices or conversion can be drawn. Grouped calendars, pagination, round trips, quota exhaustion and error paths were tested with fixtures, not additional live calls.

## Chronological replay

```sh
.venv/bin/python -m flyaway.backtest data/avia-audit/before.sqlite --profile january-core --budget 36 --seed 17
.venv/bin/python -m flyaway.backtest data/avia-audit/before.sqlite --profile january-expansion --budget 36 --seed 17
```

For each Playwright profile, four ordinary historical job starts × 36 simulated slots = **144 slots per strategy**. Excludes explicitly targeted and retry jobs. Each arm cold-starts, plans against the same snapshot at the start of an epoch, and sees only its own earlier matched responses completed strictly before that decision. A selected query with no matching first discovery attempt consumes a simulated slot but provides no price, availability or failure label. Strategies decide before the evaluator reads outcomes for the epoch. The logged comparison universe was 296 core and 576 expansion samples. No live requests are made by replay.

| Profile · strategy | Logged overlap / valid | Unknown | Unique products | Relevant | Best / regret | Valid routes | Products / 100 slots |
|---|---:|---:|---:|---:|---:|---:|---:|
| Core · current | 94 / 72 | 50 | 566 | 1 | €347 / €3 | 8 | 393.06 |
| Core · uniform | 98 / 72 | 46 | 551 | 1 | €344 / €0 | 8 | 382.64 |
| Core · adaptive | 98 / 72 | 46 | 543 | 1 | €347 / €3 | 8 | 377.08 |
| Expansion · current | 144 / 140 | 0 | 1,286 | 1 | €343 / €3 | 16 | 893.06 |
| Expansion · uniform | 144 / 143 | 0 | 1,325 | 1 | €340 / €0 | 16 | 920.14 |
| Expansion · adaptive | 144 / 144 | 0 | 912 | 0 | €384 / €44 | 16 | 633.33 |

Unique products here use price-independent fare proxies, not token counts. Relevant = displayed price and duration within the profile, no known hard failure, unknowns allowed. Each profile had one observable relevant product. Adaptive missed it in expansion. Regret is the gap to the best comparable displayed price **in this logged universe**. No confirmed baggage-inclusive totals support a qualifying price, time to qualification or missed confirmed-offer estimate. Costs are modeled at zero per lookup. Logged transmission counts equal overlap for this sample.

First displayed-budget evidence in core: current/adaptive about 42.2h, uniform 221s. Expansion: current about 66.9h, uniform 236s, adaptive none. Only adaptive expansion observed a subsequent route/date minimum decrease (about 42.2h). These times use actual logged response times, not hypothetical rescheduled latency. The replay models first discovery slots, not retries, real-time pacing, pauses or within-job counterfactual price changes. Even complete overlap does not guarantee a response at a different instant. **No measured savings or performance gain** follow from these simulations.

## Validation and next steps

- The December 13 assessment had **50 passing tests**. The v4 branch passed **71 Python tests** locally, including policy rejection, overnight offsets, concurrency, paginated accounting, delivery recovery and future-data perturbation. The FastAPI/Starlette test client emits a deprecation warning. See the [reproduction commands](../CONTRIBUTING.md#local-checks).
- The [isolated demo](demo.md) ran all 11 scenarios on a fresh n8n instance. Two intentionally failed executions distinguished loss of search coverage from a delivery failure. The [example inbox](example-report.md#how-the-message-changes) shows the decisions. These checks use synthetic prices and local SMTP.
- The December 13 assessment excluded production deployment, end-to-end live n8n delivery, paid integration, live cross-verification and live grouped calendar tests. Fast Flights cannot substantiate baggage or checkout; Aviasales often lacks full segment identity. The system preserves uncertain matches.
- Collect longer shadow histories, actual lead verification outcomes, per-market unique yield and sample propensities. Improve parsing/coverage diagnostics before modeling price trends. Compare several predetermined budgets and seeds on future data with a uniform holdout. Require better qualifying discovery and adequate coverage under the same budgets before switching strategies.
