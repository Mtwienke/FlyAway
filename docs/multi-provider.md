# Providers, scheduling and operations

## Starting with Aviasales

Register with [Travelpayouts](https://app.travelpayouts.com/profile/api-token), then copy the API token from Profile → API token into `TRAVELPAYOUTS_API_TOKEN`. A local, ignored `.keys.txt` may contain `TRAVELPAYOUTS_API_TOKEN=replace_with_your_token` on a single line. Pass it as an environment file; FlyAway does not parse the developer's home directory or bake keys into images. Keep `.keys.txt` ignored and private. Use `docker compose config -q` for validation; the full rendered config can contain secrets.

The service needs **both** `providers.aviasales.enabled: true` and a profile listing `"providers": ["aviasales"]`. Without the token, that adapter reports a configuration error and other providers still run. The shipped `config/profiles.json` and n8n workflow use only their existing transport. The [example](profiles.example.json) is a separate config with no recipient, one economy adult, a January departure window, two markets, EUR 350 displayed budget, 40 hours, and required cabin and checked bags. Change expired dates before using.

Run an isolated service from the repository root with its own DB and loopback port:

```sh
# One-time environment setup if needed:
# uv venv --python 3.13
# uv pip sync requirements-browser.txt
mkdir -p data/avia-example
cp config/airports.csv data/avia-example/
cp docs/profiles.example.json data/avia-example/profiles.json
FLYAWAY_CONFIG=data/avia-example FLYAWAY_DB=data/avia-example/example.sqlite \
.venv/bin/python - <<'PY'
import os
from pathlib import Path
import uvicorn
for line in Path(".keys.txt").read_text().splitlines():
    if line.startswith("TRAVELPAYOUTS_API_TOKEN="):
        os.environ["TRAVELPAYOUTS_API_TOKEN"] = line.partition("=")[2].strip()
uvicorn.run("flyaway.api:app", host="127.0.0.1", port=8011)
PY
```

Inspect from another terminal. Only the `search` command below requests a real lookup:

```sh
.venv/bin/python -m flyaway.cli --url http://127.0.0.1:8011 get /providers
.venv/bin/python -m flyaway.cli --url http://127.0.0.1:8011 search --profile cached-example --max-requests 1 --wait
.venv/bin/python -m flyaway.cli --url http://127.0.0.1:8011 get '/jobs/JOB_ID/decisions?shadow=true'
```

For the browser deployment, merge just the desired provider block and profiles into the real config when ready. Supply both `--env-file data/browser.env --env-file .keys.txt` before `-f compose.yaml -f compose.browser.yaml`. A rebuild/recreate is required for new code and environment variables. Plan the migration first. Existing n8n only submits its two named profiles. To schedule a separate cached profile, submit `POST /jobs/daily` with `{"profile":"cached-example"}` from a scheduling node using the same catch-up convention, or `POST /jobs` with `{"profile":"cached-example","source":"schedule"}` on a separate timer. `/jobs/daily` checks the configured local day, trigger time, previous scope and pauses; `/jobs` uses the profile's minimum scheduled interval. Neither endpoint creates a recurring timer itself.

## Data flow and scope

1. FastAPI validates the profile and resolves the airport catalogue. A provider list selects existing registered IDs. An omitted list resolves to the selected Fast Flights transport (`fast-flights-playwright` with the bridge, `fast-flights` otherwise). A disabled, unsupported or unauthorized adapter gets skipped with a reason. Separate jobs isolate providers; the single SQLite worker processes them in order.
2. The single-provider response remains `{id, created, reuse_reason}`. Multi-provider submissions also return `jobs` with provider IDs and `skipped`. The top-level ID is the first accepted job. CLI `--wait` follows all; existing n8n follows the primary only. Prefer separate profiles for separate n8n summaries. Daily notification deduplication remains per profile. No automatic fallback, cross-provider retries or extra triggers.
3. Each job snapshots the profile, markets/variants, capabilities, version and limits. A `Query` is one exact route and date pair, or one bounded outbound calendar window; passenger mix, cabin, method, market and direct constraint participate in its identity. Pages share progress and each has a charged attempt. `/jobs/targeted` preserves explicit one-way selection for the original transport. Country/inclusion/exclusion rules resolve to airports locally.
4. The planner selects queries. `requests.admit` checks the provider inside the same `BEGIN IMMEDIATE` transaction that reserves the attempt. The adapter sends one request, normalizes `SearchResponse`, and the store commits outcome, rate information, optional allowed raw bytes, offers and provenance. Failures are retained separately from valid empty results. Provider errors never require passing raw upstream bodies to logs.
5. `jobs` are executions; `queries` hold rotation progress; `attempts` are individual provider interactions; `observations.data` stores each normalized offer and its original retrieval timestamp alongside minor-unit price columns. `itineraries`, `baggage`, `verifications` and `notifications` retain their existing purpose. `observation_sources` adds provider, market, mode, provider times, match keys and event. `request_usage`, `decisions` and `enrichments` are separate evidence. Derived metrics are recomputed. Legacy attribution comes from the original job, never the current adapter. Unrecognized historical acquisition mode is `unknown`.
6. Original currency, quote, optional externally normalized amount, taxes, fees, fare family, booking option, baggage and optional metadata are distinct. No implicit FX. `Offer` models the outbound journey and `onward` models return/future legs. Instants use offsets; UTC is used for accounting and retrieval. A local calendar date is not its UTC equivalent. Fast Flights reports airport wall times without offsets; those remain local fields, not fabricated UTC instants.

### Supported requests and evidence

Fast Flights supports the existing adult-only one-way search. The canonical model accepts `adults`, `children`, `infants` and `trip: "round-trip"` with inclusive `return_from` / `return_through`; the planner excludes returns before departure. No bundled adapter supports children or infants. Aviasales accepts one-adult economy **discovery** only: no cabin or passenger guarantees. For cached round trips use `monthly: false` and exact date pairs. Restrict large origin × destination × date × return × market spaces: adaptive and uniform planning rank the entire candidate set in memory.

`preferences` supports `max_stops`, `max_layover`, `min_connection` (minutes), `allow_self_transfer`, `allow_airport_change`, `exclude_airports`, `preferred_departure_hours` and `preferred_arrival_hours`. Airport selection controls endpoints; exclusions also check known connections. Unknown mandatory conditions require verification. The report ranks within the existing hard budget/duration/baggage rules, then by verification, preferred hours, cost and airport priority. `pareto_observations` lists nondominated price/duration/stops references among eligible rows with all three values, separating total versus displayed fare and verification tier. A frontier point is not a booking confirmation.

Complete segment sequences, times and operating flight designators (or marketed ones when unavailable) allow physical comparisons including known codeshares. Provider itinerary IDs stay intact. Fare proxies additionally distinguish provider, passenger mix, cabin, seller, conditions and baggage. Multiple prices and original rows survive. Incomplete cached quotes with a designator, departure and additional details or an offer ID can be recognized as repeated indications, **not** confirmed physical matches. Missing details can leave duplicates unresolved. Repeated equivalent cached quotes across markets are linked to the earlier evidence rather than counted as new samples. `new`, `changed`, `repeat`, `expired` describe price evidence; a retrieval never extends an explicit expiry. The analytics dashboard remains for comparable live one-way observations.

## Aviasales source limits

Official references checked December 13, 2026: [v3 Data API](https://support.travelpayouts.com/hc/en-us/articles/203956163-Aviasales-Data-API), [developer guide](https://travelpayouts.github.io/slate/), [access](https://support.travelpayouts.com/hc/en-us/articles/203956083), [alerts/history](https://support.travelpayouts.com/hc/en-us/articles/41495884574866), [freshness](https://support.travelpayouts.com/hc/en-us/articles/41495676976146), [published market sheet](https://docs.google.com/spreadsheets/d/1EElk_VVBnRGaVCrQsk5s3hTR9dJsTCxJ/edit), [rate limits](https://support.travelpayouts.com/hc/en-us/articles/4402565416594). The developer root returned 404; the linked Slate documentation focuses on older methods. Periodic Data API lookups and observation history are permitted subject to limits and program terms. No redistribution assumption. The separate Flights Search API prohibits background checks and is never called here.

- HTTPS `GET /aviasales/v3/prices_for_dates`, header `X-Access-Token`, gzip, no redirects. Both endpoints describe a 48-hour source window, not a per-fare expiry. Missing `found_at` or `expires_at` stays missing. A response is indicative even if identical to a live result. No API responses, credentials or arbitrary link parameters are retained by this adapter.
- City/airport `origin`, `destination`, `departure_at` (`YYYY-MM-DD` or `YYYY-MM`), `return_at` only for returns, `one_way`, `direct`, explicit `market`, `sorting=price`, `unique=false`, `limit` 1–1,000, page 1 onwards. Date grouping can produce just one one-way fare. `pages` 1–10 is a ceiling, not a promise of complete results. The example in the docs uses `cy`, but the tested **`currency=eur`** returned `currency: eur`. Missing, conflicting or foreign currency evidence is rejected. Monthly results are filtered to exact airports, requested local dates and trip type.
- `method: "grouped_prices"` selects an optional calendar grouped by `departure_at`, without pagination or undocumented one-way parameters. Use `monthly: true` for calendar requests. Coverage measures answered requests, not coverage of every day in a window. An empty scope may reflect filtering, sparse caches or grouping.
- The market is a user-search audience, not automatically a country code. `cn` and `de` are absent from the published list. `ru` and `us` are reasonable trial audiences for both directions and international routes. `at`, `nl`, `fr`, `it`, `pl`, `es` and other listed European markets are candidates for comparison, not proven best choices. See the [bounded checks](evaluation.md#integration-check). Query only useful markets; every market costs another slot.
- `prices_for_dates` replaces several legacy cheap/direct/destination methods. Origin-only popularity sorting and `get_popular_directions` do not establish exact airport/date coverage. `get_latest_prices` adds discovery dates but limited itinerary identity; v2 month/week/nearest-place matrices also return city or country aggregates, sometimes outside the requested scope. They are not wired into airport monitoring. These caches are not a complete historical archive.

## Budgets, shadow mode and diagnostics

`search.max_requests` is per provider job including pagination, retries and verification. Listing multiple providers creates separate budgets. The tighter profile/provider concurrency, retry and timeout bounds apply. Provider `limits` fields and units appear in the example. Day and month windows are UTC; second and minute windows roll. `null` disables optional operator quotas, zero day/month prevents requests. The two v3 endpoints share a conservative hard ceiling of 600 requests/minute even if an operator requests more. Local defaults for Aviasales are 1/s, 30/min, 100/day, 1,000/month, one concurrent, 15s timeout, 1h TTL, 6h minimum refresh and 72h maximum wait. A TTL suppresses a duplicate lookup rather than minting another observation. Unknown transmission counts conservatively; confirmed unsent attempts do not. Accounting is shared by jobs using the **same SQLite database**; other clients using the token are outside this ledger.

`cost_micros`, `daily_micros`, `monthly_micros` use integer millionths of EUR and default to zero. A positive estimate requires sufficient remaining daily and monthly limits. No paid connector is supplied. Retryable failures use exponential delay plus jitter, within the original time/slot limits. Access restrictions, 429, `Retry-After`, zero reported remaining capacity and repeated failures can persist a cooldown. The legacy transport keeps its existing restriction pause and per-job failure thresholds by default. A provider circuit uses `circuit_failures` within `cooldown_seconds`; zero disables that circuit.

To collect evidence on an existing profile, add under its `search`:

```json
"optimization": {"strategy":"shadow","seed":17,"exploit":0.60,"explore":0.25,"expected_interval_hours":24}
```

`current` is default and preserves `mode` (`prioritized` or `comprehensive`). `shadow` executes current ordering and records adaptive proposals without extra requests. `uniform` rotates least-recent attempts with seeded ties. Only explicit `adaptive` uses the heuristic for execution. Keep `verify_cached: false` unless an already configured live search is permitted. With it true, recent promising cached observations for the same profile can raise live adaptive priority. Put the cached provider first for same-submission discovery. The comparison uses an already allocated live slot and records corroboration, uncertainty, absence or failure. It never upgrades the cached quote to verified. A separate live repeat within `max_rechecks` is still subject to the existing strict verification rules.

The weighted mean uses bounded features in `scheduling.WEIGHTS` (override via `optimization.weights`): median price competitiveness, proximity to target, MAD, latest change, novelty, age, uncertainty, urgency, reliability, coverage, date span, cost and cached leads. At most 20 observed minima per query contribute. Repeated cache retrievals lengthen holds. A seeded 60/25/15 exploitation/exploration/oldest rotation is subordinate to refresh constraints and deadline reservations. The maximum wait is a planning target based on expected cadence and historical first profile run for unseen candidates. Sleep, retries, blocks, changing scopes and time limits can prevent it. Insufficient slots produce a warning. This is a per-provider allocator, not a global economic optimizer.

Use `python -m flyaway.cli get PATH` in the service:

| Path | Evidence |
|---|---|
| `/providers` | Configured/disabled providers, policy, last success, cooldown, response counts by market/mode/event, usage, remaining requests and spend |
| `/schedule`, `/jobs` | Configured trigger, queued provider jobs and selected searches still pending; actual timer lives in n8n |
| `/jobs/ID/decisions?shadow=true` | Rationale, features, scores, position, coverage warning and first later logged attempt of that query. Check `observed_in_run`: a later run is not a counterfactual for this one. Null = unknown. |
| `/jobs/ID/queries`, `/jobs/ID/result` | Actual attempts, deferred state, coverage and `awaiting_verification` observation IDs. All selections and up to 500 adaptive/uniform postponements per plan are retained. |
| `/jobs/ID/observations`, `/itineraries/ID/history`, `/flights/PHYSICAL_KEY/offers` | Normalized data, repeated observations, price changes and separate provider offers. Legacy stored reports remain their original snapshots. |

## Migration and rollback

`flyaway.audit` opens SQLite read-only. Never copy a live SQLite main file without its WAL. Use SQLite's backup API. For example, with the original local Compose deployment and a **fresh** output folder:

```sh
mkdir -m 700 data/upgrade-check
docker run --rm --pull=never --network none --user 0:0 \
  -v flyaway_data:/data:ro -v "$PWD/data/upgrade-check:/out" flyaway-flyaway \
  python -c 'import os,sqlite3; s=sqlite3.connect("file:/data/flyaway.sqlite?mode=ro",uri=True); p="/out/before.sqlite"; os.close(os.open(p,os.O_CREAT|os.O_EXCL,0o600)); d=sqlite3.connect(p); s.backup(d); d.close()'
.venv/bin/python -m flyaway.audit data/upgrade-check/before.sqlite --inventory > data/upgrade-check/v2.json
.venv/bin/python -m flyaway.migrate data/upgrade-check/before.sqlite --copy-to data/upgrade-check/trial.sqlite > data/upgrade-check/v3.json
.venv/bin/python -m flyaway.audit data/upgrade-check/before.sqlite > data/upgrade-check/before.json
.venv/bin/python -m flyaway.audit data/upgrade-check/trial.sqlite > data/upgrade-check/after.json
cmp data/upgrade-check/before.json data/upgrade-check/after.json
```

At service startup the file lock precedes migration. A v1/v2 upgrade automatically creates `backup-vN-*/before.sqlite` and `inventory.json` **beside the DB**, rehearses on a temporary backup, then validates the source and upgrades it transactionally. Schema scripts run in order. Checks include foreign keys, integrity, exact table definitions and ordered row digests (raw BLOBs hashed); v1→v2 adds the nullable verification column. v3 adds side tables/indexes. Current profile/airport metadata sync and ordinary retention run separately after migration. Keep backups private and off-volume too.

Rollback: pause submissions, drain and stop the upgraded worker. Preserve **the entire upgraded volume**, including WAL, SHM, any newer observations and all backups. Restore the verified pre-upgrade backup via SQLite backup into a **fresh volume** as `flyaway.sqlite` owned by UID 10001, with no stale sidecars. Verify with `flyaway.audit --inventory`, point a Compose override at the restored volume, and use the matching pre-upgrade code/config/image before restarting. Inspect queued jobs and catch-up state before resuming timers. A restore only includes data as of the backup; reconcile later evidence separately from the preserved volume. Never just decrement `user_version`.

## Extension points

- Implement `models.Provider`: stable identifier, safe version/capability metadata and async `search(query, timeout)` returning one normalized `SearchResponse` per attempt. Keep secrets in the adapter, classify errors without response bodies, and validate supported scopes via `Registration.variants`. Add the registration in `providers.build_registry` or inject a `Registry` in `create_app`. Default unknown history/background policy fails closed for new adapters; `existing()` is only for the historical transport. See `tests/test_aviasales.py::ExampleProvider` and the registration test. New importer-only capabilities need their own ingestion entry point.
- Append permitted supplemental facts using `Store.enrich(itinerary_id, "catalogue-v1", {"terminal":"2"})`. Read `/itineraries/ID/enrichments`. No mutation of fare, original supplier or verification state.
- Implement `Strategy.select(candidates, context) -> Selection` without provider calls. Register in `scheduling.STRATEGIES`, add the config literal, then add a replay arm and tests for deterministic choices and time boundaries. Use [the replay commands and metrics](evaluation.md#chronological-replay). For future bandits, state can include bounded route/date, recency, cost, coverage and reliability features; actions are permitted queries or deferrals. Reward distinct qualifying discoveries and confirmed reductions minus request cost and coverage debt. Log propensities for randomized decisions, censored outcomes and delays. Use rolling chronological holdouts, drift checks and equal budgets before trying UCB, Thompson sampling or contextual models. A logged policy changes what is observable.
