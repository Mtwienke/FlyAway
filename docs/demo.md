# Run the synthetic demo

[Watch the 1:46 walkthrough](flyaway-demo.mp4) · [Read an example report](example-report.md) · [Inspect the n8n graphs](../n8n/demo)

The demo exercises the real n8n engine, HTTP API, worker, SQLite database, dashboard and SMTP delivery. The two fare adapters generate responses locally. The cache adapter feeds synthetic envelopes through the Aviasales parser. Mailpit catches the email. The worker is on an internal Docker network with no provider credentials, browser bridge or production volume.

## Start

Use Docker with Compose v2 from the repository root. The first build needs internet access to download images and packages. It can take several minutes to install n8n's database and seed 5,292 observations (21 days × 252 searches).

```sh
docker compose -f compose.demo.yaml up -d --build --wait --wait-timeout 240
```

1. Open [FlyAway Analytics](http://localhost:8502). In **Simulation lab**, select **Rare €340 fare** and click **Run in n8n**. Wait for `completed · delivered`.
2. Read **Daily monitor**. Look for CAN → MUC on the 14th, **1** live search within budget and **252 / 252** valid. One valid answer is explicitly empty, so only 251 searches have prices.
3. Open [Mailpit](http://localhost:8026) and read the message beginning `[DEMO]`. It asks you to check baggage and checkout. Try **Repeat last trigger**; the message count stays the same.
4. Open **Flexibility**. Choose Munich (`MUC`), Xi'an (`XIY`) and the 10th. Compare that baseline with changing just the date, just the airport and both. In **Connection**, select `CAN → MUC` to see the date that dips below €350.
5. Try **Cached indication only**. The €320 quote appears separately; the live budget-hit count falls to zero. Check the different subject in Mailpit.

No n8n login is needed for these steps. To explore the canvas, open the [demo editor](http://localhost:5680/), complete the local owner setup if prompted, then open [Daily monitoring → Executions](http://localhost:5680/workflow/FlyAwayDaily2027/executions). Select an execution to trace the green path. The default editor port for a separate installation is 5678. Use a separate browser profile if both n8n instances use the same hostname and cookies.

![Demo execution in n8n, following the fare opportunity path through Notify Once](images/n8n-daily.png)

## Scenarios

Run one scenario at a time. The dashboard and CLI use the **same** webhook, database and inbox. Each distinct scenario runs once per Shanghai calendar day. Repeating an earlier scenario reuses its batch; the dashboard still shows the most recently created batch for that day. Earlier messages and executions remain inspectable.

```sh
python3 scripts/demo.py opportunity
python3 scripts/demo.py duplicate
python3 scripts/demo.py cached --json
```

| CLI name | What to check |
|---|---|
| `normal` | Full coverage, no fare under the target, daily summary. |
| `opportunity` | One €340 displayed fare, zero verified offers. |
| `duplicate` | Repeat the last submission after it finishes; no new job or email. Run another scenario first. |
| `cached` | A €320 cache indication and no qualifying live search. |
| `drop` | XIY → FRA falls to €365. A material drop can be worth checking above budget. |
| `partial` | 36 invalid live answers; 216/252 valid and a coverage warning. |
| `offline` | Both live jobs wait, then resume. A 15-minute production delay takes four seconds here. |
| `quota` | Cache request allowance is zero. Live jobs continue. |
| `unavailable` | Cache adapter unavailable. The report lists skipped work and degraded status. |
| `failed` | Neither provider returns a valid answer. n8n delivers a failure report and marks the execution failed. |
| `delivery-failure` | An invalid demo recipient exercises the SMTP error path. Look for an operator incident and a failed claim in `/outbox`. |

The last two scenarios **intentionally return HTTP 500**. The first error already notified the recipient; the second needs a separate operator message. To submit without Python:

```sh
curl -sS -H 'Content-Type: application/json' \
  -d '{"scenario":"offline"}' http://127.0.0.1:5680/webhook/flyaway-demo
docker compose -f compose.demo.yaml exec -T flyaway python -m flyaway.cli get /outbox
```

## Walkthrough transcript

The video has on-screen captions. It combines recorded actions and enlarged views of actual demo executions. Dates move with the demo start date; observations, price changes and shadow selections depend on the order of the scenarios.

| Time | What happens in the recording |
|---|---|
| 0:00 | An exchange student needs a €350 flight home. Seven origins × four destinations × nine dates give 252 live slots. |
| 0:07 | After a normal day, the dashboard submits a simulated opportunity. n8n polls four provider jobs and branches on coverage before considering a fare alert. |
| 0:25 | Guangzhou → Munich shows €340, down €90. The notification workflow claims the batch, sends to Mailpit and records its receipt. Baggage and the final total are unknown. |
| 0:43 | The second trigger ends at **Nothing Due**. No duplicate mail or searches. |
| 0:53 | A €320 cached quote gets a summary. Invalid results lead to a coverage warning. An outage delays both live jobs; an email failure triggers operator escalation. |
| 1:16 | Compare the nine departure dates. The example changes from €510 to €340 when both airport and date can move, before getting to the airport. Rotate the history chart. |
| 1:32 | The 50-slot shadow selection missed the best observed fare in this run. Four plans used no additional fare requests. |
| 1:39 | Start the local stack and open the simulation lab. |

## Stop, reset or run the integration check

```sh
docker compose -f compose.demo.yaml stop
```

`up` reuses the demo volumes. Mailpit's inbox is ephemeral; it can be empty after a restart even if SQLite still remembers delivery. For a fresh run, the following deletes **the `flyaway-demo` project's state**, including its local n8n owner, workflow edits and demo history. Use the full `-f compose.demo.yaml` command.

```sh
docker compose -f compose.demo.yaml down -v
docker compose -f compose.demo.yaml up -d --build --wait --wait-timeout 240
python3 scripts/check_demo.py
```

The check needs an untouched stack. It runs all 11 scenarios, including both expected errors. Reset once more for an interactive session. For startup problems, inspect `docker compose -f compose.demo.yaml ps` and `docker compose -f compose.demo.yaml logs --tail 60`. The local ports are 8502, 5680 and 8026. Wait for n8n readiness and the first snapshot; refresh the page if it was open during startup.
