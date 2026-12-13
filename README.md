# FlyAway

Self-hosted one-way flight monitoring for an existing n8n instance. n8n schedules and polls asynchronous jobs; an internal FastAPI service uses Fast Flights, tracks observations and search coverage in SQLite, and returns a report. The default notification channel is a local report in n8n and SQLite. No paid API or LLM is required.

**Local deployment (2026-12-10):** Fast Flights uses a dedicated Playwright/Chrome profile on the Mac. An n8n test with Chrome visible and unattended returned and saved 9 live XIY → FRA itineraries for January 5; the lowest displayed fare was EUR 730. Headless results were intermittent. The daily schedule remains unpublished pending a repeat successful end-to-end test. See [Playwright setup](#playwright-transport) and the [provider findings](docs/provider.md).

## Run locally

From the project directory (for example, `~/Coding/FlyAway`):

```sh
# One-time network setup; the current deployment already has this network.
docker network create --internal flyaway_internal
docker network connect flyaway_internal n8n  # substitute the existing n8n container name if different

# Current Playwright deployment (see the next section for initial Chrome setup).
docker compose --env-file data/browser.env -f compose.yaml -f compose.browser.yaml up -d --build --wait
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
.venv/bin/python -m flyaway.browser XIY FRA 2027-01-05

# Start the bridge and have macOS load it at subsequent logins.
.venv/bin/python scripts/setup_browser_bridge.py
ln -s "$PWD/data/local.flyaway.browser.plist" "$HOME/Library/LaunchAgents/local.flyaway.browser.plist"
launchctl bootstrap "gui/$(id -u)" "$PWD/data/local.flyaway.browser.plist"
docker compose --env-file data/browser.env -f compose.yaml -f compose.browser.yaml up -d --build --wait
```

`data/` is ignored and contains the dedicated browser profile, token and bridge log. Use `launchctl print "gui/$(id -u)/local.flyaway.browser"` for local status. If the browser needs a new consent choice, let the current job finish before opening the visible probe. The unattended browser stops when Google requests consent or challenges access. It only opens the stock Flights entry point for automated results; the `/travel/flights/search` links in reports are for manual review.

With the override, the default is `china-germany-browser-pilot`: XIY → FRA or MUC, January 5–7, **one query per run**, with six combinations rotated over successive executions. The Mac must be running, awake, and logged in for the browser bridge to work. Use Compose without the override to switch back to direct HTTP if that transport becomes usable.

For one **visible, unattended** n8n test, start `.venv/bin/python -m flyaway.browser_bridge --headed --port 8766` in a separate terminal. In the project directory, point the existing service at that bridge and the one-query test profile:

```sh
FLYAWAY_BROWSER_BRIDGE=http://host.docker.internal:8766 \
FLYAWAY_DEFAULT_PROFILE=china-germany-browser-smoke \
docker compose --env-file data/browser.env -f compose.yaml -f compose.browser.yaml up -d --wait
```

Run the n8n manual trigger once. Unlike the interactive `--visible` probe, the `--headed` bridge exits the search if a consent prompt or access challenge appears. After testing, stop the temporary bridge and start Compose with the usual browser override, without the two temporary environment values.

To run a larger batch with reusable tabs, start the bridge with `--headed --tabs 2 --port 8766`. Point Compose at that port as above, without the `FLYAWAY_DEFAULT_PROFILE` override, and invoke the selected profiles explicitly:

```sh
docker compose exec -T flyaway python -m flyaway.cli search --profile january-core --wait
docker compose exec -T flyaway python -m flyaway.cli search --profile january-expansion --wait
```

These profiles cover all dates January 7–15, 2027 for their respective departure airports, with FRA, MUC, DUS and BER as destinations. They plan 108 and 144 combinations, respectively, and space starts by at least two seconds even when a lookup overlaps. The bridge keeps an independent navigation guard per tab and refuses new browser requests after an access restriction. Review the first report before starting the second if there are deferred searches or access errors.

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
```

`search` without `--wait` returns immediately with the job ID; the service continues the job. The REST equivalent is `POST /jobs` (`profile`, optional `max_requests`, optional `mode`), followed by `GET /jobs/{id}` and `GET /jobs/{id}/result`. The query endpoint includes the latest successful timestamp for each combination, including ones deferred this run. An observation links back to a gzipped upstream body at `GET /attempts/{id}/raw`, if retained. The API is unauthenticated by design for trusted containers on this network; do not attach untrusted containers or publish the API without adding authentication.

### Use n8n

- **Current installation:** open [FlyAway — daily flight monitoring](http://127.0.0.1:5678/workflow/FlyAwayDaily2027) and use **Execute workflow**. The manual trigger uses at most two provider requests. Open the **Local Report** output or the saved execution to read the report.
- **Fresh import:** import [`n8n/flyaway.json`](n8n/flyaway.json) with **Import from File**, or use the following CLI commands once after checking that `FlyAwayDaily2027` is unused:

  ```sh
  docker exec n8n n8n list:workflow
  docker cp n8n/flyaway.json n8n:/tmp/flyaway-workflow.json
  docker exec n8n n8n import:workflow --input=/tmp/flyaway-workflow.json
  docker exec -e N8N_RUNNERS_BROKER_PORT=5681 n8n n8n execute --id=FlyAwayDaily2027 --rawOutput
  ```

  The alternate broker port is for the CLI process only; it lets the execution test run alongside the existing n8n server. Use the UI's **Publish** (or **Activate** on older n8n) after a live fare test succeeds. **Unpublish** to stop scheduled runs. The Schedule Trigger and workflow settings own the actual cron and time zone; edit those on the imported workflow when changing the schedule. For fresh imports, `python scripts/build_workflow.py` builds the JSON from `default_schedule` in the configuration.
- **Notifications:** `local` works immediately without credentials. For SMTP, set the profile's notification `channel` to `email`, add `email_from` and `email_to`, and restart FlyAway. Select your SMTP credential in **Send Email (configure SMTP)** in n8n. Keep the password in the n8n credential store. The email branch claims a summary/alerts once before sending and records the result; it doesn't automatically retry a failed or ambiguous send, which could duplicate a delivered message. The report remains available locally.

## Profiles and coverage

Edit [`config/profiles.json`](config/profiles.json), then `docker compose restart flyaway`. The service validates profiles and airports at startup. The separate comprehensive profile `china-germany` covers 263 China/Hong Kong airports and 38 German airports over January 5–15, 2027, inclusive: **109,934 eligible combinations** before dates expire. Both profiles use a EUR 350 budget for one economy adult, with a 40-hour limit, one cabin bag and one checked bag of at least 20 kg. Cutoff dates use the profile's `departure_timezone`; n8n and daily summary cadence use the schedule time zone.

- Airport rules select public-data airports by country, scheduled service and airport type. Explicit `include` and `exclude` lists handle exceptions. All requested IATA codes were verified against the separate [OurAirports subset](config/airports.csv). Run `python scripts/update_airports.py` to reproduce it from the pinned public-domain snapshot. Extend the script's country subset for additional countries, or add catalogue entries with a verified IATA code and the same CSV columns.
- Add profiles under `profiles` and choose one via `--profile NAME`, `POST /jobs`, or the profile URL in an n8n workflow. Change `default_profile` to switch the default. Profiles have independent query and notification histories. By default another request for an active profile reuses its job; setting `allow_overlap` permits multiple outstanding jobs, still serialized by the one SQLite worker.
- **Prioritized:** weights XIY and major German destinations first, then accessible origins and hubs; recent comparable amounts help order previously searched routes. A configured fraction of discovery slots rotates through oldest-attempted or never-attempted combinations. **Comprehensive:** uses the full eligible space in least-recently-attempted order across runs, using airport priorities to break ties. Both stop at configured limits; neither can cover this profile before the dates expire at the default request rate. For deeper practical coverage, use a smaller profile with explicit airports and dates.
- Defaults: 12 requests per scheduled run, one at a time, at least 8 seconds between starts across jobs, up to 5 minutes per run, 20-second request timeout, one retry on transient errors with exponential backoff, and at most one route/date recheck. Requests, retries and rechecks share the budget. A restriction stops new requests and pauses all profiles for at least 24 hours (or longer if indicated by the provider). Pending jobs survive restart; an in-flight job is recorded as interrupted and later jobs use persisted progress. Once the departure window ends, the profile makes no provider requests.
- A combination counts toward coverage only once, after a separate result or explicit empty response. Invalid responses, failures, blocks, and interrupted requests are itemized; untouched combinations are deferred. The denominator is all configured airport pairs × still-eligible dates, irrespective of budgets. This is coverage of submitted searches that returned valid data; Google may return only a subset of fares.
- Optional `positioning_costs` map airport codes to reliable amounts in the configured currency. Positioning affects ranking only, with the amount shown separately. Unknown positioning is not a confirmed zero cost. Price comparisons use exact minor units and the configured currency; no FX estimates are used.
- Raw bodies and historical jobs, observations and notifications are retained for 14 and 365 days respectively by default. Change `retention` in the configuration. Reports are historical snapshots as of the stated retrieval/completion time. Latest search timestamps are kept separately for rotation.

## Fare analytics

With the FlyAway search container running, export the saved history and start the independent dashboard:

```sh
python3 analytics/refresh.py
docker compose -f compose.analytics.yaml up -d --build --wait
```

Open [FlyAway Analytics](http://127.0.0.1:8501). The **Travel dates** tab compares the cheapest fares across connections as boxplots and shows coverage for each date. **Connection** shows the cheapest displayed fare by departure date for a selected route and research day, with a €350 reference line. **Compare destinations** shows one line per destination for a selected departure airport. The legend compares each route’s fares with its own earlier averages, matching on departure date. **3D history** shows the selected route across all research days in the departure window. Fares are one-way economy for one adult, in EUR and up to 40 hours, with baggage and checkout totals unverified.

The export uses the latest valid discovery response per provider, connection, departure date and Berlin research day. A later successful search that returns no offers replaces an earlier fare that day; an error does not. Coverage counts the connections selected from the recorded search history in the departure window.

Re-run `python3 analytics/refresh.py` after searches, or run it from a separate scheduler with `docker` on its `PATH`. Use **Reload snapshot** if the dashboard is already open. The refresh reads SQLite inside the existing search container in read-only mode and atomically replaces `data/analytics/fares.json`. If the refresh fails, the dashboard keeps its previous snapshot. The dashboard mounts only the ignored snapshot directory and can run while searches are stopped.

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
| macOS says `python3.13` was blocked from modifying apps | Leave **Privacy & Security → App Management** off for Python. macOS attributed the request to Python because it launched Google Chrome; FlyAway does not need permission to modify installed apps. Chrome still reached Google Flights with that permission denied. |
| Google error payload or unrecognized results | Check `docker compose logs flyaway` and the retained attempt body. Upstream errors and unrecognized layouts are excluded from coverage. |
| n8n cannot reach FlyAway | Check `docker compose ps`, the shared bridge and `docker exec n8n node -e 'fetch("http://flyaway:8000/health").then(async r=>console.log(r.status,await r.text()))'`. |
| Offer is partial or unseen | Check the report's unknown requirements and `/queries`. Fast Flights cannot substantiate baggage weight, checkout price or a booking link. A second identical fare is still partial. |

`flyaway/models.py` defines the provider contract and normalized data. `fast_flights_provider.py` handles Fast Flights queries and response parsing, and `browser_provider.py` uses the local Playwright transport. Add a future adapter implementing `search`, capability reporting and search-link generation, then supply it to `create_app`. The runner, SQLite schema, verification and reporting use normalized offers and do not depend on Google-specific fields.
