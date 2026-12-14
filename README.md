# FlyAway

**Flight monitoring for travellers who can change airports and dates to stay within budget.**

As an exchange student in China, I wanted to get home to Germany for **€350**. I could leave from Xi'an or travel to another airport, land in several German cities and fly on any of nine days. A price alert for one route on one date would have missed most of my options.

I built FlyAway to check **7 departure airports × 4 destinations × 9 dates = 252 combinations** and tell me which fares were worth verifying. It also tells me which searches failed, so a quiet day doesn't look like proof that every flight is too expensive.

[Watch the 1:46 demo (MP4)](docs/flyaway-demo.mp4) · [Read the walkthrough](docs/demo.md#walkthrough-transcript) · [Explore the n8n workflows](docs/workflows.md) · [See the evidence](docs/evaluation.md)

![Synthetic run in n8n: submit a daily batch, wait for the providers, route a fare opportunity and deliver one report](docs/images/n8n-daily.png)

## Try it with Docker

From the repository root, with Docker Compose v2:

```sh
docker compose -f compose.demo.yaml up -d --build --wait --wait-timeout 240
```

1. Open the [simulation lab](http://localhost:8502). Select **Rare €340 fare** and click **Run in n8n**.
2. Read the [local email](http://localhost:8026). The Guangzhou → Munich fare is under budget, but baggage and the final total still need checking.
3. Choose **Repeat last trigger**. Check that the inbox count stays the same. Then try **Cached indication only**: a cheaper €320 quote does **not** count as a live budget hit.

The demo requires no API key, browser setup or n8n account. It uses real workflows, SQLite, FastAPI, Streamlit and SMTP with **synthetic providers and 21 days of generated history**. Mail stays in Mailpit. To inspect executions in the [n8n editor](http://localhost:5680), complete the optional local owner setup.

```sh
python3 scripts/demo.py offline  # optional CLI: simulate connection loss and recovery
docker compose -f compose.demo.yaml stop
```

[All 11 scenarios, reset and integration checks →](docs/demo.md)

![FlyAway's synthetic dashboard separates a €340 live result, a €410 cache indication and 252 valid searches](docs/images/dashboard.png)

## What did flexibility buy me?

In the **synthetic example** below, fixing Xi'an and the 10th gives a €510 fare to Munich. Moving the date alone gets to €476; changing airports alone gets to €442. Allowing both brings Guangzhou on the 14th into view at €340. That €170 difference is a reason to check the train fare to the airport, baggage and checkout price before choosing.

![Dashboard compares the same destination and research day under four sets of constraints](docs/images/flexibility.png)

## What the real searches showed

| Evidence | Result | Decision |
|---|---|---|
| [December 10–13, 2026 sample](docs/evaluation.md#historical-sample) | **8 of 7,052** comparable displayed fare observations were at or below €350. Rows include repeated quotes. | Surface rare leads for manual review. |
| [December 14 run](docs/evaluation.md#operational-results--december-14-2026) | **252 attempted**: 215 valid, 34 invalid and 3 failed. Lowest displayed: €416 Core and €343 Expansion. | Show gaps separately; resume remaining routes after connectivity problems. |
| [Historical replay](docs/evaluation.md#chronological-replay) | In Expansion, 36 slots per run found €340 with uniform selection, €343 with current ordering and €384 with the adaptive heuristic. | Keep adaptive execution **opt-in**. It missed the best observed fare. |

These are sampled prices, not savings or confirmed tickets. The [December 15–28 provider comparison](docs/multi-provider.md#daily-evaluation) is scheduled separately. As of December 14 its results are pending.

## How it works

```mermaid
flowchart LR
    S["Schedule or demo webhook"] --> N["n8n · Daily monitoring"]
    N -->|Submit and poll| F["FastAPI · job worker"]
    F --> L["Fast Flights · live search"]
    F --> C["Aviasales Data API · cached"]
    F <--> D[("SQLite")]
    F -->|Read-only snapshot| A["Streamlit"]
    N -->|Route by outcome| M["n8n · Notifications"]
    M -->|Claim and receipt| F
    M --> R["Local report or SMTP"]
    N -. Failure .-> E["n8n · Error handler"]
```

- **n8n** owns the schedule, waits, coverage and price branches, delivery and escalation. Three [generated workflows](n8n) keep these decisions visible on the canvas.
- **Python** plans the search, checks each provider's permissions and limits, records attempts and normalizes offers. A cached price stays indicative even if a live search displays the same amount.
- **SQLite** stores the job, query, attempt, observation and report history. A later trigger can recover a finished report. An uncertain email send requires reconciliation before retrying.
- **Streamlit** reads an atomically replaced snapshot. Compare [dates](docs/images/travel-dates.png), [routes](docs/images/connection.png), [destinations](docs/images/destinations.png) and [history](docs/images/history.png). Four [shadow plans](docs/images/shadow.png) test smaller budgets without sending extra searches.

## Run it for your own trip

| Mode | Requirements | Start here |
|---|---|---|
| Synthetic demo | Docker Compose only | [Guided demo](docs/demo.md) |
| Live searches | Self-hosted n8n and FastAPI; the tested browser setup uses macOS, Chrome and Playwright | [Installation and operations](docs/operations.md) |
| Live + cached discovery | Live setup plus a Travelpayouts token and an enabled discovery window | [Aviasales Data API setup](docs/multi-provider.md#starting-with-aviasales) |

The [original profile](config/profiles.json) preserves my January 7–15, 2027 itinerary. For another trip, start with [six rolling examples](docs/profiles.rolling.json) and [configure dates, airports, positioning costs and budgets](docs/configuration.md).

**Limits:** Fast Flights uses an unofficial interface. Layout changes, outages and access restrictions can reduce coverage. Aviasales supplies cached indications through its Data API only. Neither source establishes a baggage-inclusive checkout price. FlyAway does not book tickets. The live API is designed for a trusted private network.

## Engineering notes

- [Architecture and design decisions](docs/architecture.md) · [Workflow routing and recovery](docs/workflows.md) · [Example notification](docs/example-report.md)
- [Provider findings](docs/provider.md) · [Quotas, matching and extension points](docs/multi-provider.md) · [Evaluation method and replay](docs/evaluation.md)
- [Development and tests](CONTRIBUTING.md) · [CI workflow](.github/workflows/ci.yml) · [Security](SECURITY.md) · [Changelog](CHANGELOG.md)

## License

FlyAway’s original code and n8n workflow definitions are available under the [MIT License](LICENSE). Third-party software, data and services remain subject to [their own terms](THIRD_PARTY_NOTICES.md).
