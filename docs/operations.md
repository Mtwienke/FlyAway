# Live installation and operation

For a credential-free run use the [demo](demo.md). The commands here configure a **live installation** with an existing self-hosted n8n instance. The worker starts no recurring timer on its own. If upgrading an existing deployment, read [upgrade and rollback](#upgrade-and-rollback) first.

## 1. Prepare the worker

Use Docker Compose v2. The example assumes a container named `n8n`. Create the internal network once and attach only trusted containers. If a separate Compose project recreates n8n, reconnect its replacement or declare this external network in that project.

```sh
docker network create --internal flyaway_internal
docker network connect flyaway_internal n8n
mkdir -p data/analytics
```

The worker publishes no host port. n8n calls `http://flyaway:8000` over the shared bridge; a second network provides outbound access. SQLite lives on the `flyaway_data` named volume. The worker runs as UID 10001, which must be able to write to the snapshot directory. On Linux, grant that UID access to `data/analytics` if necessary. The internal API has **no user authentication**.

Review the [profile and date settings](configuration.md) before enabling real searches. The checked-in schedule is tied to January 2027. For direct HTTP transport:

```sh
docker compose up -d --build --wait
docker compose exec -T flyaway python -m flyaway.cli get /preflight
```

The direct HTTP transport returned a consent redirect in my [live tests](provider.md). The tested daily setup instead uses the browser bridge below. A missing Travelpayouts token prevents cached discovery; it does not prevent Fast Flights from working. During an active dual-provider window, a missing cache provider triggers a degradation warning.

## 2. Playwright transport

This deployment uses a logged-in, awake Mac, OrbStack, Google Chrome, Python 3.13 and `uv`. The bridge binds to `127.0.0.1:8765` and requires its own bearer token. OrbStack reaches it through `host.docker.internal`; loopback routing varies by Docker runtime. Use a dedicated profile. The optional visible probe makes **one live lookup**; replace the example date if expired.

```sh
uv venv --python 3.13
uv pip sync requirements-browser.txt
.venv/bin/python -m flyaway.browser XIY FRA 2027-01-05 --visible
```

Handle an ordinary consent choice yourself in that window. Automated browsing stops for consent or a challenge. The browser uses the normal Flights entry point for searches; report links are for manual review.

```sh
.venv/bin/python scripts/setup_browser_bridge.py --headed --tabs 2
mkdir -p "$HOME/Library/LaunchAgents"
install -m 644 data/local.flyaway.browser.plist "$HOME/Library/LaunchAgents/local.flyaway.browser.plist"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/local.flyaway.browser.plist"
docker compose --env-file data/browser.env -f compose.yaml -f compose.browser.yaml up -d --build --wait
```

The setup script creates a private token and LaunchAgent configuration only if absent. `data/` contains the token, browser profile and log. Keep the checkout and `.venv` at their original paths. For an existing KeepAlive agent, finish any active job, then reload updated bridge code with `launchctl kill SIGTERM "gui/$(id -u)/local.flyaway.browser"`. A bridge predating `/connectivity` must be reloaded. Two reusable tabs still share the configured interval between search starts.

Use a separate browser window for manual fare checks. With reusable tabs, the bridge's authenticated `/health` reports `browser_connected`, `open_tabs` and the configured `reusable_tabs`. It reports `degraded` if Chrome exits or a tab closes. Reading health leaves Chrome alone.

The next authenticated connectivity check or search replaces closed tabs. If the entire Chrome session ended, the bridge waits for active lookups to finish, releases the old profile lock and relaunches Chrome with the same profile, display mode and tab count. Each tab gets its navigation guard before use. Recovery never replays a search or clears an access restriction. If preflight cannot restore the session, the January jobs retry after 15 minutes without spending live search slots.

For the extended setup, [configure the Data API token](multi-provider.md#starting-with-aviasales), then run:

```sh
docker compose --env-file data/browser.env --env-file .keys.txt \
  -f compose.yaml -f compose.browser.yaml up -d --build --wait
```

Use the same overrides and environment files for subsequent `up` operations. Running only `docker compose up` can switch an existing deployment back to direct HTTP. Configuration files are mounted; a profile edit needs `docker compose restart flyaway`. Environment or image changes require recreation.

## 3. Check readiness and enable n8n

```sh
docker compose ps
docker compose exec -T flyaway python -m flyaway.cli get /preflight
docker compose exec -T flyaway python -m flyaway.cli get /providers
docker compose exec -T flyaway python -m flyaway.cli get /schedule
docker compose exec -T flyaway python -m flyaway.cli get /evaluation
docker exec n8n node -e 'fetch("http://flyaway:8000/health").then(async r=>console.log(r.status,await r.text()))'
```

Expect a healthy worker, a `ready` bridge if configured and the intended timezone, date windows, providers and slot limits. `/preflight` checks configuration and the local bridge without requesting fares. `/evaluation` exists only with the evaluation block. The following **optional live smoke test** uses the one-query January profile:

```sh
docker compose exec -T flyaway python -m flyaway.cli search --profile china-germany-browser-smoke --wait
```

Then [import and publish the three workflows](workflows.md#import-into-an-existing-n8n-instance). In the editor, **Executions → Consolidated Daily Report** shows results and delivery. A catch-up check can finish at **Nothing Due**. The production **Manual Search** button starts both live profiles, even during the trial.

## 4. Dashboard and inspection

```sh
docker compose -f compose.analytics.yaml up -d --build --wait
```

Open [FlyAway Analytics](http://127.0.0.1:8501). The worker publishes `data/analytics/fares.json` at startup and when jobs start, pause for connectivity or finish. Open dashboards check every 15 seconds. **Reload snapshot** rereads the file; `python3 analytics/refresh.py` rebuilds it from a running worker. Neither starts a search. The dashboard can serve the latest export while the worker is stopped.

| Tab | Question |
|---|---|
| Daily monitor | Which jobs are pending? Which live searches were valid? What did each [shadow budget](images/shadow.png) see on an evaluation day? |
| [Flexibility](images/flexibility.png) | What changes if I move my airport, departure date or both? Include known positioning costs when configured. |
| [Travel dates](images/travel-dates.png) | How do route minima and priced route counts vary by departure day? |
| [Connection](images/connection.png) | When does a route cross my displayed-price target? |
| [Compare destinations](images/destinations.png) | How does each destination compare with its own earlier averages for matching departure dates? |
| [3D history](images/history.png) | How did the observed prices for one connection change across research days? |

The monitor uses Shanghai schedule days. The charts use Berlin research days and one-way, one-adult economy quotes in EUR up to 40 hours. The last **valid** discovery answer wins per provider, market, route, departure window and research day. A later valid empty answer replaces an earlier fare; a later error leaves the previous valid answer with its latest attempt state. A monthly indication appears only on a returned date. The sidebar filters affect the fare charts, not the scheduled batch. Without an evaluation block, the dashboard shows the five fare tabs.

```sh
docker compose exec -T flyaway python -m flyaway.cli get /jobs
docker compose exec -T flyaway python -m flyaway.cli report JOB_ID
docker compose exec -T flyaway python -m flyaway.cli get '/jobs/JOB_ID/queries?limit=50&offset=0'
docker compose exec -T flyaway python -m flyaway.cli get /jobs/JOB_ID/observations
docker compose exec -T flyaway python -m flyaway.cli get /itineraries/ITINERARY_ID/history
docker compose exec -T flyaway python -m flyaway.cli get /outbox
```

`search` submits a job; `--wait` follows it. The API equivalent is `POST /jobs` with `profile` and optional `mode` or `max_requests`, then `GET /jobs/{id}` and `GET /jobs/{id}/result`. A full manual profile run can count toward today's scheduled coverage. Avoid full manual runs before a trial day if you need comparable shadow decisions. For more endpoints see [diagnostics](multi-provider.md#budgets-shadow-mode-and-diagnostics).

## Upgrade and rollback

1. Save your existing Compose overrides, image/version, active workflow exports, settings and config privately. Record the current schedule and check `/schedule` and n8n executions. Choose a quiet window. Unpublish the main timer and let active work finish.
2. Take a consistent backup and [rehearse on a copy](multi-provider.md#migration-and-rollback). Allow room for the off-volume backup, trial copy and at least two additional copies beside the database. Verify all original table digests. Do not copy just the main file from a live WAL database.
3. Rebuild the worker with its original environment files and overrides. Startup migrates v1, v2 or v3 to v4. Validate health, provider limits, coverage, pending jobs and `/outbox` before publishing. Upgrade the dashboard alongside the worker.
4. Import the linked workflows and verify the referenced IDs. Publish the children first and the timer last. Confirm timezone, catch-up schedule and a single active timer. Check the first automatic execution. If upgrading from v3 during a trial, earlier evaluations can be read from job snapshots, but they have no v4 delivery receipts.
5. To roll back, first stop submissions, drain and stop the worker. Follow the [restore procedure](multi-provider.md#migration-and-rollback) using the saved code, workflows and verified pre-upgrade backup. Keep later observations in the preserved upgraded volume.

## Troubleshooting

| Symptom | Check |
|---|---|
| n8n cannot reach the worker | Run the `/health` command above. Check `docker network inspect flyaway_internal` for both containers. |
| `Workflow is not active` at Notify Once | Confirm `FlyAwayNotify` and `FlyAwayErrors` are published in the same project and n8n has applied the publications. Check `/outbox` before any manual rerun. |
| Bridge unavailable | Check that the Mac is awake and logged in, `launchctl print "gui/$(id -u)/local.flyaway.browser"`, `data/browser-bridge.log` and the token file used by Compose. Chrome does not require granting Python App Management access. |
| `Could not relaunch Chrome` or `Could not restore guarded Chrome tabs` | Check `data/browser-bridge.log` for `browser_repair_failed`, `browser_relaunched` or `browser_tab_replaced`. Make sure no other process is using the dedicated profile. Leave the profile lock intact. If `/health` lacks `browser_connected`, reload the idle bridge as described above. |
| Google connectivity failed | Check `retry_at` in `/schedule` (UTC). The worker retries automatically after 15 minutes. A restriction or consent request is a separate, persisted pause. |
| Invalid results or no verified quote | Check the attempt states, `/providers` and unknown conditions in the report. An invalid layout is not an empty response. Fast Flights cannot substantiate baggage weight or checkout. |
| Missing email | Inspect the notification sub-workflow, SMTP receipts and [outbox](workflows.md#reconcile-an-uncertain-send). Avoid automatic resends. |
| Dashboard stale | Compare its timestamp with `docker compose logs --tail 60 flyaway`. Verify write access to the snapshot directory, free space and the read-only dashboard mount. |

`docker compose stop` stops the live worker without deleting the database. Stop the independent dashboard with `docker compose -f compose.analytics.yaml stop`. Pause the n8n schedule for planned downtime.
