# Configure a trip

The [original configuration](../config/profiles.json) preserves the January 2027 case study. The [rolling examples](profiles.rolling.json) are a separate configuration that remains usable after those dates. The [Pydantic schema](../flyaway/config.py) validates profiles, airport references, monetary precision and the schedule at startup.

## Start with a private copy

```sh
mkdir -p data/my-config
cp config/airports.csv data/my-config/
cp docs/profiles.rolling.json data/my-config/profiles.json
```

| Example profile | Scope |
|---|---|
| `exchange-student` | Three origins, two destinations and a nine-day window 30–38 days ahead. |
| `fixed-destination` | Frankfurt from three airports over three days. |
| `flexible-window` | One route over 31 days, rotating under a smaller budget. |
| `airport-comparison` | Three origins with illustrative travel-to-airport costs. |
| `budget-traveller` | Cabin bag only, €300 target. |
| `cached-discovery` | Aviasales monthly indications only, requiring a Data API token. |

Select a profile with `--profile NAME` or `POST /jobs`. To validate the file without starting a worker or contacting a provider:

```sh
.venv/bin/python - <<'PY'
from pathlib import Path
from flyaway.config import load_config
config, airports = load_config(Path("data/my-config"))
print(config.default_profile, list(config.profiles), len(airports))
PY
```

To mount the copy for a **new** installation, save this override as `data/my-config.yaml`. Compose resolves relative paths against the first Compose file, `compose.yaml`. Use `-f compose.yaml -f data/my-config.yaml` for the worker. If using the browser, include `-f compose.browser.yaml` **before** the custom override and supply `--env-file data/browser.env`. The browser override otherwise defaults to a pilot profile from the original setup.

```yaml
services:
  flyaway:
    environment:
      FLYAWAY_DEFAULT_PROFILE: exchange-student
    volumes:
      - ./data/my-config:/config:ro
```

The rolling file has no evaluation block. For a standalone profile generate a separate export with `python3 scripts/build_workflow.py --config data/my-config/profiles.json --output data/my-workflows`. For the linked batch workflows, start from the original config instead, keep `evaluation` and specify its monitored profiles, date range and discovery provider. The worker and [workflow generator](workflows.md#change-schedules-or-enable-smtp) must read the same schedule. Use `/preflight` to review resolved dates, per-provider plans, caps, configuration problems and bridge status. It estimates feasibility; actual throughput also depends on latency, shared usage and cooldowns.

## Choose comparable options

- **Airports.** `include` and `exclude` accept IATA codes. Country rules use airports with scheduled service and selected types. Explicit inclusions add exceptions; exclusions win. Origins and destinations must be nonempty and disjoint. The [OurAirports subset](../config/airports.csv) covers China, Hong Kong and Germany. [The refresh script](../scripts/update_airports.py) pins its source revision. Extend the country filter before adding other countries.
- **Dates.** Use inclusive `date_from` / `date_through` or `"relative_dates": {"from_days": 30, "through_days": 38}` for a one-way trip. Offsets are 0–730 days; a window spans at most 366 dates. Resolution uses `departure_timezone` at submission, then freezes the actual dates for that job. Elapsed dates are excluded. The schedule timezone controls daily submissions independently.
- **Fares.** Enter `budget` as a decimal string in the requested currency. One adult in economy, a 40-hour limit, one cabin bag and one checked bag of at least 20 kg describe the original trip. Unknown mandatory conditions need confirmation. `positioning_costs` are separate from the fare. In the Flexibility tab, opting into known costs excludes origins with no amount recorded.
- **Scope.** The scheduled Core origins are XIY, CGO and TFU. Expansion adds PEK, PVG, CAN and HKG. Each checks FRA, MUC, DUS and BER for January 7–15: 108 + 144 slots. The broader `china-germany` profile has 263 × 38 × 11 = 109,934 possible searches before expiry, far more than its default 12-request run can cover.
- **Planning.** `prioritized` favours preferred airports and known competitive routes while reserving discovery slots. `comprehensive` rotates least-recently attempted combinations. Both respect per-job time, request and retry limits. `optimization.strategy` defaults to `current`; `shadow` records proposed choices without sending them. See [policy and budget details](multi-provider.md#budgets-shadow-mode-and-diagnostics).
- **Providers.** Omitting `providers` uses the selected Fast Flights transport. Standalone profiles can explicitly request the cached adapter. The linked monitor selects its own live transport and injects cache work only during the configured trial. Return journeys and passenger types depend on [adapter capabilities](multi-provider.md#supported-requests-and-evidence).
- **Notifications.** A linked batch has a single delivery channel and recipient. `local` is the production default. Both profiles must agree on any `email` settings. Keep SMTP credentials in n8n and private recipient details outside Git.
- **Retention.** Permitted raw bodies expire after 14 days by default. Aviasales bodies are never retained. `history_days` (365 by default) expires old notifications, delivered batch envelopes, unused job shells and cached rotation prices. Jobs with attempts, original observations, decisions and accounting remain. Plan storage for continued growth.
