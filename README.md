# FlyAway

Self-hosted flight monitoring for an existing n8n instance. n8n schedules and polls asynchronous jobs; an internal FastAPI service runs provider jobs, tracks observations and search coverage in SQLite, and returns a report. The default notification channel is a local report in n8n and SQLite. No paid API or LLM is required.

The daily workflow searches `january-core` followed by `january-expansion` at **08:00 Asia/Shanghai**. If the Mac sleeps through the start, n8n checks every 15 minutes while it is awake and queues any missing batch for that day. It uses two visible, unattended Chrome tabs in the dedicated Playwright profile. See [Playwright setup](#playwright-transport) and the [provider findings](docs/provider.md).

## January monitoring and shadow evaluation

**December 15–28, 2026 (Shanghai):** the scheduled workflow adds 24 Core and 32 Expansion Aviasales Data API lookups to the full 108 + 144 Fast Flights plan. It scores daily shadow budgets of 25, 50, 100 and 150 live lookups without sending those requests. On December 29 the schedule automatically returns to Fast Flights alone. Manual searches use Fast Flights throughout. Aviasales supplies cached indications; even a fresh response does not confirm availability, bags or checkout cost.

Both January profiles check Google connectivity before starting live searches. When offline, FlyAway keeps the jobs pending and retries in 15 minutes. A streak of invalid results prompts a connection check; when online, the worker continues through the remaining routes. See [daily operation](docs/multi-provider.md#daily-evaluation) for the limits, recovery and report fields.

```sh
docker compose exec -T flyaway python -m flyaway.cli get /evaluation
docker compose exec -T flyaway python -m flyaway.cli get /schedule
docker compose exec -T flyaway python -m flyaway.cli get /evaluation/results
```

- [Operator and extension guide](docs/multi-provider.md): isolated [example profile](docs/profiles.example.json), Travelpayouts token, markets, quotas, shadow mode, diagnostics, migration and rollback.
- [Implementation and evaluation report](docs/evaluation.md): December 2026 backup, historical statistics, bounded integration check, and chronological replay. The first simulation favors keeping adaptive execution off.

On the first v1/v2 upgrade the service saves a private SQLite backup and rehearses schema v3 on a copy before upgrading. Allow space for **two additional database copies**. To inspect a saved copy without starting a service or making searches:

```sh
.venv/bin/python -m flyaway.audit data/avia-audit/before.sqlite
.venv/bin/python -m flyaway.backtest data/avia-audit/before.sqlite --profile january-expansion --budget 36 --seed 17
```

## Run locally

From the project directory (for example, `~/Coding/FlyAway`):

```sh
# One-time network setup; the current deployment already has this network.
docker network create --internal flyaway_internal
docker network connect flyaway_internal n8n  # substitute the existing n8n container name if different

# Current Playwright deployment (see the next section for initial Chrome setup).
docker compose --env-file data/browser.env --env-file .keys.txt -f compose.yaml -f compose.browser.yaml up -d --build --wait
docker compose ps
docker compose logs -f flyaway
docker compose stop
```

Compose starts only FlyAway. It publishes no host port; n8n calls `http://flyaway:8000` on the shared internal bridge. A separate Compose network allows outbound connections. The `flyaway_data` volume holds the SQLite database and survives stopping or recreating FlyAway. If n8n is recreated separately, reconnect its replacement to the internal network.

### Playwright transport

The bridge runs on the Mac so it can reopen the same dedicated Chrome profile in which consent was handled. It listens only on `127.0.0.1:8765`; OrbStack reaches it through `host.docker.internal` with a locally generated bearer token. It doesn't use your regular Chrome profile or require a paid API key.

```sh
# One-time installation on macOS with Google Chrome installed.
uv venv --python 3.13
uv pip sync requirements-browser.txt

# If Google asks for consent, make your choice in the FlyAway Chrome window.
.venv/bin/python -m flyaway.browser XIY FRA 2027-01-05 --visible

# Create the LaunchAgent with two reusable tabs and load it at subsequent logins.
.venv/bin/python scripts/setup_browser_bridge.py --headed --tabs 2
install -m 644 data/local.flyaway.browser.plist "$HOME/Library/LaunchAgents/local.flyaway.browser.plist"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/local.flyaway.browser.plist"
docker compose --env-file data/browser.env --env-file .keys.txt -f compose.yaml -f compose.browser.yaml up -d --build --wait
```

`data/` is ignored and contains the dedicated browser profile, token and bridge log. [Set the Aviasales token](docs/multi-provider.md#starting-with-aviasales) in `.keys.txt`; omit that `--env-file` argument for a browser-only install. Use `launchctl print "gui/$(id -u)/local.flyaway.browser"` for local status. After upgrading an existing KeepAlive bridge, let the current job finish, then reload its code with `launchctl kill SIGTERM "gui/$(id -u)/local.flyaway.browser"`. This is required for the new authenticated `/connectivity` endpoint. If the browser needs a new consent choice, let the current job finish before opening the visible probe. The unattended browser stops when Google requests consent or challenges access. It only opens the stock Flights entry point for automated results; the `/travel/flights/search` links in reports are for manual review.

With the override, unqualified CLI searches still use the one-query `china-germany-browser-pilot` profile. The n8n workflow selects its own two January profiles explicitly. The Mac must be running, awake, and logged in for the browser bridge to work. Use Compose without the override to switch back to direct HTTP if that transport becomes usable.

To check the bridge with a single live lookup, use the smoke profile:

```sh
docker compose exec -T flyaway python -m flyaway.cli search --profile china-germany-browser-smoke --wait
```

To run either full batch independently of n8n, select its profile:

```sh
docker compose exec -T flyaway python -m flyaway.cli search --profile january-core --wait
docker compose exec -T flyaway python -m flyaway.cli search --profile january-expansion --wait
```

These profiles cover all dates January 7–15, 2027 for their respective departure airports, with FRA, MUC, DUS and BER as destinations. They plan 108 and 144 combinations, respectively, and space starts by at least two seconds even when a lookup overlaps. The bridge keeps an independent navigation guard per tab and refuses new browser requests after an access restriction.

### Use the service

```sh
# Limited live test of the default profile; obeys the persisted provider cooldown.
docker compose exec -T flyaway python -m flyaway.cli search --max-requests 2 --wait

# Full configured per-run budget (still bounded, including in comprehensive mode).
docker compose exec -T flyaway python -m flyaway.cli search --mode comprehensive --wait

# Find past runs, get the same human-readable report, or inspect a query page.
docker compose exec -T flyaway python -m flyaway.cli get /jobs
docker compose exec -T flyaway python -m flyaway.cli report JOB_ID
docker compose exec -T flyaway python -m flyaway.cli get '/jobs/JOB_ID/queries?limit=50&offset=0'
docker compose exec -T flyaway python -m flyaway.cli get /jobs/JOB_ID/observations
docker compose exec -T flyaway python -m flyaway.cli get /itineraries/ITINERARY_ID/history
docker compose exec -T flyaway python -m flyaway.cli get /provider
docker compose exec -T flyaway python -m flyaway.cli get /providers
docker compose exec -T flyaway python -m flyaway.cli get /schedule
docker compose exec -T flyaway python -m flyaway.cli get '/jobs/JOB_ID/decisions?shadow=true'
```

`search` without `--wait` returns immediately with the job ID; the service continues the job. The REST equivalent is `POST /jobs` (`profile`, optional `max_requests`, optional `mode`), followed by `GET /jobs/{id}` and `GET /jobs/{id}/result`. The query endpoint includes the latest successful timestamp for each combination, including ones deferred this run. An observation links back to a gzipped upstream body at `GET /attempts/{id}/raw`, if retained. The API is unauthenticated by design for trusted containers on this network; do not attach untrusted containers or publish the API without adding authentication.

### Use n8n

- **Current installation:** open [FlyAway — daily flight monitoring](http://127.0.0.1:5678/workflow/FlyAwayDaily2027) → **Executions** → the scheduled run → **Consolidated Daily Report**. Catch-up executions that found no new work end at **Nothing Due**. **Execute workflow** starts a real, manual Fast Flights search for both January profiles.
- **Fresh import:** import [`n8n/flyaway.json`](n8n/flyaway.json) with **Import from File**, or use the following CLI commands once after checking that `FlyAwayDaily2027` is unused:

  ```sh
  docker exec n8n n8n list:workflow
  docker cp n8n/flyaway.json n8n:/tmp/flyaway-workflow.json
  docker exec n8n n8n import:workflow --input=/tmp/flyaway-workflow.json
  docker exec n8n n8n publish:workflow --id=FlyAwayDaily2027
  ```

  Alternatively use the UI's **Publish** (or **Activate** on older n8n) to enable the schedule, and **Unpublish** to stop scheduled runs. When changing the schedule, edit `default_schedule` in the configuration, restart FlyAway, then run `python scripts/build_workflow.py`, import and re-publish. With `catch_up: true`, the cron has one daily start time; FlyAway checks each profile against the current calendar day in the configured time zone before queuing it.
- **Notifications:** the evaluation uses local reporting only. Enabling SMTP and regenerating the workflow switches to the individual profile workflow instead of the evaluation. For SMTP, set the profile's notification `channel` to `email`, add `email_from` and `email_to`, and restart FlyAway. Regenerate and import the workflow, then select your SMTP credential in the profile's **Send Email (configure SMTP)** node before publishing. The email branch claims a summary or alert once before sending and records the result.

## Profiles and coverage

Edit [`config/profiles.json`](config/profiles.json), then `docker compose restart flyaway`. The service validates profiles and airports at startup. The separate comprehensive profile `china-germany` covers 263 China/Hong Kong airports and 38 German airports over January 5–15, 2027, inclusive: **109,934 eligible combinations** before dates expire. Both profiles use a EUR 350 budget for one economy adult, with a 40-hour limit, one cabin bag and one checked bag of at least 20 kg. Cutoff dates use the profile's `departure_timezone`; n8n and daily summary cadence use the schedule time zone.

- Airport rules select public-data airports by country, scheduled service and airport type. Explicit `include` and `exclude` lists handle exceptions. All requested IATA codes were verified against the separate [OurAirports subset](config/airports.csv). Run `python scripts/update_airports.py` to reproduce it from the pinned public-domain snapshot. Extend the script's country subset for additional countries, or add catalogue entries with a verified IATA code and the same CSV columns.
- Add profiles under `profiles` and choose one via `--profile NAME`, `POST /jobs`, or the profile URL in an n8n workflow. Change `default_profile` to switch the default. Profiles have independent query and notification histories. By default another request for an active profile reuses its job; setting `allow_overlap` permits multiple outstanding jobs, still serialized by the one SQLite worker.
- **Prioritized:** weights XIY and major German destinations first, then accessible origins and hubs; recent comparable amounts help order previously searched routes. A configured fraction of discovery slots rotates through oldest-attempted or never-attempted combinations. **Comprehensive:** uses the full eligible space in least-recently-attempted order across runs, using airport priorities to break ties. Both stop at configured limits; neither can cover this profile before the dates expire at the default request rate. For deeper practical coverage, use a smaller profile with explicit airports and dates.
- Defaults: 12 requests per scheduled run, one at a time, at least 8 seconds between starts across jobs, up to 5 minutes per run, 20-second request timeout, one retry on transient errors with exponential backoff, and at most one route/date recheck. Requests, retries and rechecks share the budget. A restriction stops new requests and pauses all profiles for at least 24 hours (or longer if indicated by the provider). Pending jobs survive restart; an in-flight job is recorded as interrupted and later jobs use persisted progress. Once the departure window ends, the profile makes no provider requests.
- A combination counts toward coverage only once, after a separate result or explicit empty response. Invalid responses, failures, blocks, and interrupted requests are itemized; untouched combinations are deferred. The denominator is all configured airport pairs × still-eligible dates, irrespective of budgets. This is coverage of submitted searches that returned valid data; Google may return only a subset of fares.
- Optional `positioning_costs` map airport codes to reliable amounts in the configured currency. Positioning affects ranking only, with the amount shown separately. Unknown positioning is not a confirmed zero cost. Price comparisons use exact minor units and the configured currency; no FX estimates are used.
- Eligible raw bodies expire after 14 days by default. Aviasales bodies are never retained. `history_days` (365 by default) expires notifications, unused job shells and cached rotation prices. Jobs with attempts, original observations, decisions and accounting are preserved; plan storage accordingly. Reports are historical snapshots as of the stated retrieval/completion time.

## Fare analytics

With the FlyAway search container running, start the independent dashboard:

```sh
docker compose -f compose.analytics.yaml up -d --build --wait
```

Open [FlyAway Analytics](http://127.0.0.1:8501). **Daily monitor** shows recent Core and Expansion coverage, pending jobs and Google connectivity retries. During the evaluation, select a Shanghai schedule day to see the same provider results and shadow-budget scores as n8n. The sidebar filters apply to the four fare charts.

**Travel dates** compares the cheapest fares across connections as boxplots and shows coverage for each date. **Connection** shows the cheapest displayed fare by departure date for a selected route and research day, with a €350 reference line. **Compare destinations** shows one line per destination for a selected departure airport. The legend compares each route’s fares with its own earlier averages, matching on departure date. **3D history** shows the selected route across all research days in the departure window. Fares are one-way economy for one adult, in EUR and up to 40 hours, with baggage and checkout totals unverified.

Charts use the latest valid discovery response per provider, connection, departure date and Berlin research day. A later valid empty response replaces an earlier fare that day; an error does not. The provider selector keeps live prices separate from each Aviasales market. Cached series appear when a market returns eligible quotes. A monthly indication is plotted on its actual travel date; a gap means no eligible cached quote was observed.

FlyAway publishes `data/analytics/fares.json` at startup and when jobs start, pause for connectivity or finish. Open dashboards check for changes every 15 seconds. The exporter reads SQLite in one read-only transaction and atomically replaces the file. A failed export leaves the previous snapshot available. Streamlit mounts only the snapshot directory, read-only, and can run while searches are stopped. For a manual rebuild use `python3 analytics/refresh.py`. **Reload snapshot** rereads the file without starting searches.

## Tests and troubleshooting

```sh
uv venv --python 3.13
uv pip sync requirements-browser.txt  # use requirements.txt for the direct HTTP profile alone
.venv/bin/python -m unittest discover -s tests -v
```

The deterministic suite uses generated response fixtures or a mocked provider and separate SQLite files. It covers parsing, search links, inclusive/expired dates, ordering, money, baggage, retry and restriction handling, coverage, restart recovery, rechecks, history and notification deduplication. Use the limited live command above separately.

| Symptom | Check |
|---|---|
| Consent redirect or access challenge | The report shows the persisted pause deadline; restarting will not clear it. For Playwright, regain normal access through the visible dedicated browser only if Google offers its ordinary consent choice. FlyAway never selects it. |
| `Local Chrome bridge is unavailable` | Check that the Mac is awake and logged in, then check `launchctl print "gui/$(id -u)/local.flyaway.browser"` and `data/browser-bridge.log`. |
| Google connectivity check failed or local check unavailable | Inspect `/schedule` for `retry_at` (UTC). Check the Mac's connection and that the running bridge has been upgraded. The worker retries automatically; a manual run is unnecessary. |
| macOS says `python3.13` was blocked from modifying apps | Leave **Privacy & Security → App Management** off for Python. macOS attributed the request to Python because it launched Google Chrome; FlyAway does not need permission to modify installed apps. Chrome still reached Google Flights with that permission denied. |
| Google error payload or unrecognized results | Check `docker compose logs flyaway` and the retained attempt body. Upstream errors and unrecognized layouts are excluded from coverage. |
| n8n cannot reach FlyAway | Check `docker compose ps`, the shared bridge and `docker exec n8n node -e 'fetch("http://flyaway:8000/health").then(async r=>console.log(r.status,await r.text()))'`. |
| Offer is partial or unseen | Check the report's unknown requirements and `/queries`. Fast Flights cannot substantiate baggage weight, checkout price or a booking link. A second identical fare is still partial. |

`flyaway/models.py` defines the common contract; `flyaway/providers.py` registers adapters and policies. See [adding a provider, enrichment or strategy](docs/multi-provider.md#extension-points).
