# Reading a FlyAway report

## Synthetic opportunity

This excerpt comes from the [recorded demo](demo.md). It ran `normal` and then `opportunity`. The February dates are generated. The €90 drop compares the same simulated fare with the earlier check, not with a purchased ticket.

```text
[DEMO] FlyAway · Displayed fare within budget · check bags and checkout · 2026-12-14

SIMULATED · opportunity · FlyAway · consolidated monitoring · 2026-12-14
Monitoring: completed
Displayed prices; verify baggage, availability and checkout.
core · demo-cache: 24 requests, 24/24 valid, 0 deferred, 0 empty, 0 failed, 24 rows · completed
core · demo-live: 108 requests, 108/108 valid, 0 deferred, 1 empty, 0 failed, 107 rows · completed
expansion · demo-cache: 32 requests, 32/32 valid, 0 deferred, 0 empty, 0 failed, 32 rows · completed
expansion · demo-live: 144 requests, 144/144 valid, 0 deferred, 0 empty, 0 failed, 144 rows · completed
Aviasales · indicative only. Empty monthly windows mean missing cache coverage.
Lowest live search fares:
  CAN–MUC 2027-02-14 · 340.00 EUR · PARTIALLY_VERIFIED · down 90.00 EUR
```

![The demo opportunity and an earlier summary in the local Mailpit inbox](images/mailpit.png)

- **Coverage**: 108 + 144 live answers, including one explicitly empty search. The 24 + 32 cache requests each address one market and month, not one departure date.
- **Price**: `PARTIALLY_VERIFIED` means the itinerary and displayed price still have unknown conditions. `INDICATIVE` marks a cached or stale quote. A `VERIFIED` alert requires a timely matching check, known baggage and a qualifying total. Neither bundled source confirms those checkout details.
- **Decision**: the live target hit routes to **Fare Opportunity**. A cheaper cached indication alone produces a summary. For failed or missing searches, inspect the coverage warning rather than inferring that all flights are expensive.
- **Shadow evidence**: the 50-slot plan missed the observed hit in this recording. The actual run still checked all 252 combinations.

![Synthetic plans compared with the same day's live minimum](images/shadow.png)

## How the message changes

These are excerpts from Mailpit during an [end-to-end run](../scripts/check_demo.py) with synthetic data. Each scenario changes a different decision in n8n.

### A cheaper cache indication

```text
[DEMO] FlyAway · Daily summary · 2026-12-14
…
Lowest live search fares:
  CGO–DUS 2027-02-09 · 425.00 EUR · PARTIALLY_VERIFIED
…
Cached indications (may change):
  CAN–BER 2027-02-14 · 320.00 EUR · uncertain ru
```

In `cached`, the €320 price came from the simulated `ru` market. The live search for that route and date did not reproduce it. The daily summary shows the lead; zero live searches met the €350 target.

### An incomplete search

```text
[DEMO] FlyAway · Partial coverage · 2026-12-14
…
core · demo-live: 108 requests, 72/108 valid, 0 deferred, 1 empty, 36 failed, 71 rows · partial
  One or more combinations did not return valid results
…
expansion · demo-live: 144 requests, 144/144 valid, 0 deferred, 0 empty, 0 failed, 144 rows · completed
```

In `partial`, the 36 invalid Zhengzhou responses leave 216/252 valid live answers. One answer explicitly reported no offers. That counts as a valid search; the 36 unknowns do not.

### A failed search versus a failed send

| Scenario | Mailpit subject | Result to inspect |
|---|---|---|
| `failed` | `[DEMO] FlyAway · Monitoring failed · 2026-12-14` | Neither provider supplied a valid answer. n8n delivered the failure report, then stopped at **Monitoring Failed**. The error workflow suppressed a second email. |
| `delivery-failure` | `FlyAway · operator action required` | The searches completed. **Notify Once** failed and the error workflow sent an operator message. The batch remained `failed` in `/outbox` for [reconciliation](workflows.md#reconcile-an-uncertain-send). |

## Historical example · restricted live request

An earlier version of the manual workflow attempted XIY → FRA on 2026-12-10 for 2027-01-05. It reached its Local Report node. Google redirected to consent, so the fare was **unknown**. This excerpt omits the execution identifier.

```text
Daily summary

FlyAway · Xi'an and China/Hong Kong to Germany · January 2027
… blocked · HTTP 302 (Google consent redirect); provider paused until 2026-12-11T01:41:06.499961+00:00
As of 2026-12-10T01:41:06.591881+00:00 · 1.33 seconds
Coverage: 0/109934 eligible airport/date combinations (0.0000%); 263 departures × 38 arrivals × 11 dates.
Attempted 1: 0 with results, 0 empty, 1 failed (1 blocked, 0 invalid), 0 interrupted. Deferred 109933.
Provider calls: 1 (0 rechecks), 0 uncertain after interruption. Itinerary rows 0; unique 0; within displayed-price budget 0; promising 0; verified 0.
No verified matching offers were found within the successfully searched combinations.
Provider errors: HTTP 302 (Google consent redirect) × 1
```

[Google Flights search used for the attempt](https://www.google.com/travel/flights/search?tfs=GhoSCjIwMjctMDEtMDVqBRIDWElZcgUSA0ZSQUIBAUgBmAEC&hl=en&curr=EUR).
