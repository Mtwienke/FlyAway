# Architecture decisions

FlyAway runs on one host. The main challenge is deciding what the evidence means when some searches fail, providers answer at different levels of detail, and a notification can fail independently of the search.

## 1. Keep orchestration visible in n8n

The [three workflows](workflows.md) own timers, waits, branching, presentation, SMTP and escalation. Native IF, Switch and Edit Fields nodes make the decision path inspectable in an execution. Two small Code nodes format the message and attach the delivery receipt. The graphs are generated to keep workflow IDs, references and the configured timezone consistent; CI checks both sets against their generators.

[FastAPI](../flyaway/api.py) owns job state, provider interaction and evidence. A batch is an asynchronous operation: submit once, then poll a read-only resource. Waiting never spends another provider request. This keeps a slow browser or unavailable provider out of the lifetime of a single HTTP call. It also means n8n and the worker need a shared API contract and independent health checks.

## 2. Record attempts separately from offers

```mermaid
flowchart LR
    B["Monitor batch"] -->|membership| J["Jobs: profile + provider"]
    J --> A["Attempts"]
    Q["Queries: route + dates + variants"] --> A
    J --> P["Decisions: executed + shadow"]
    A --> U["Request usage"]
    A --> O["Observations"]
    I["Itineraries"] --> O
    O --> S["Source, market, time, identity"]
    O --> V["Baggage and verification"]
```

A query can have many attempts; an attempt can have no observations. An explicit empty result counts as coverage. A timeout, block or unrecognized response leaves an unknown. Repeated prices are stored with their own retrieval timestamps. Physical itinerary matches, fare conditions and route/date price agreement are different comparisons. The [matching code](../flyaway/matching.py) keeps uncertainty when identifiers are incomplete. Amounts use integer minor units with an explicit currency.

SQLite WAL fits a single service with one worker and bounded parallel lookups. A file lock excludes a second process. `BEGIN IMMEDIATE` serializes [request reservations](../flyaway/requests.py) and [report claims](../flyaway/batches.py), while HTTP calls occur outside database transactions. A queued job survives a restart. On restart, the worker marks in-flight attempts interrupted. It resumes connectivity-enabled jobs at their remaining unattempted slots and marks other running jobs interrupted. A controlled connectivity delay persists the plan and next wake time. Horizontal workers would need a shared scheduler, ownership leases and coordinated provider limits.

## 3. Enforce policy at the provider boundary

A [registration](../flyaway/providers.py) declares capabilities, limits, variants and usage policy. New adapters need explicit background and history permissions for scheduled storage. The existing transport retains its legacy policy. Each provider has separate jobs, cooldowns and accounting. A missing cache token cannot consume the live request budget. A fallback would change both the evidence and the cost, so the system records skipped providers instead.

The live adapter submits a route/date search. The Aviasales **Data API** returns cached indications, optionally across an entire month for one market. The cache can influence a proposed selection; it cannot establish that a ticket is available. See [source limits](multi-provider.md#aviasales-source-limits).

## 4. Persist the report independently of the poller

The [v4 table](../flyaway/schema_004.sql) stores the batch scope, exact job membership, skipped work and delivery state. A scheduled catch-up can recover a finished report after n8n restarts. Multiple pollers are acceptable; only one claim can win. The receipt is idempotent, but the external mail send cannot participate in a SQLite transaction. [Reconciliation](workflows.md#reconcile-an-uncertain-send) handles ambiguous acceptance.

## 5. Compare smaller plans before using them

The [planner](../flyaway/planning.py) records choices before the responses arrive. Each shadow budget sees its own earlier selections during the trial, starting from the same prior history. Scoring uses only the actual responses of that job. Unknown outcomes stay unknown. Daily budgets are shared between the two profiles, not multiplied by their number. The [replay](evaluation.md#chronological-replay) missed a low Expansion fare, so an operator must explicitly select `adaptive` to let the heuristic direct requests outside shadow mode.

## 6. Give the dashboard a read-only projection

The [exporter](../analytics/export.py) reads a consistent SQLite snapshot, writes a temporary JSON file and atomically replaces the previous export. Automatic and [manual refreshes](../analytics/refresh.py) use the exporter installed in the running worker so that it matches the deployed schema. Streamlit mounts only the snapshot directory read-only. A failed export leaves the previous view intact. The UI can lag the worker and shows its export time. In the demo only, a separate control sends a scenario to n8n. The dashboard never needs a database connection, mail password or provider token.
