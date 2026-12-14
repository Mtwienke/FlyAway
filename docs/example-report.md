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
