# Changelog

## Unreleased

FlyAway’s original code and workflow definitions are now licensed under [MIT](LICENSE).

### Automation and reliability

- Split monitoring, report delivery and incident handling into three linked n8n workflows. Route partial coverage, provider degradation, price opportunities and failed monitoring separately.
- Add SQLite schema v4 for report membership, single-consumer claims and delivery receipts. Recover completed, unclaimed scheduled reports after a lost poll. Hold uncertain SMTP sends for explicit reconciliation.
- Match the local day and search scope before reusing a pending job. Exclude reused manual work from retrospective shadow scoring when it has no prior decisions.
- Restore closed tabs and relaunch the dedicated Chrome session on the next connectivity check or search after Chrome exits. Preserve navigation guards, access restrictions and the existing search queue.

### Data and evaluation

- Add a provider registry, independent usage limits, request reservations, normalized provenance and itinerary comparisons. Schema v3 indexes historical observations and attempts without changing their retrieval timestamps.
- Add Aviasales Data API discovery, optional chronological replay and four shadow budgets. Preserve all 108 Core and 144 Expansion live combinations for the January trip. Adaptive execution requires explicit configuration.
- Persist Google connectivity retry deadlines and resume the remaining plan. Add a read-only summary of exported trial results with missing days and unknown selections.

### Demo and analytics

- Provide a separate Docker Compose stack with synthetic providers, seeded history, published demo workflows and local SMTP capture. Add end-to-end checks for 11 scenarios.
- Add rolling one-way dates, example profiles, preflight diagnostics, automatic dashboard snapshots, flexibility comparisons and a recorded walkthrough.
- Use the running worker's exporter for manual refreshes. Keep valid cached quotes from earlier pages when pagination ends with an empty answer.

### Upgrade notes

Back up SQLite and the published workflows, rehearse the [v4 migration](docs/multi-provider.md#migration-and-rollback), then [import all three graphs](docs/workflows.md#import-into-an-existing-n8n-instance). Refresh the browser bridge for `/connectivity`. The production default is local reporting. Existing installations with SMTP need regenerated workflows and n8n credential selection.
