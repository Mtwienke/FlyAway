# Example report — actual n8n manual execution

Live provider attempt on 2026-12-10, XIY → FRA for 2027-01-05. No fares were returned. The workflow reached its Local Report node; the report records the upstream restriction.

```text
Daily summary

FlyAway · Xi'an and China/Hong Kong to Germany · January 2027
Execution 22876a10a59942aaa71adfa284397084 · blocked · HTTP 302 (Google consent redirect); provider paused until 2026-12-11T01:41:06.499961+00:00
As of 2026-12-10T01:41:06.591881+00:00 · 1.33 seconds
Coverage: 0/109934 eligible airport/date combinations (0.0000%); 263 departures × 38 arrivals × 11 dates.
Attempted 1: 0 with results, 0 empty, 1 failed (1 blocked, 0 invalid), 0 interrupted. Deferred 109933.
Provider calls: 1 (0 rechecks), 0 uncertain after interruption. Itinerary rows 0; unique 0; within displayed-price budget 0; promising 0; verified 0.
No verified matching offers were found within the successfully searched combinations.
Provider errors: HTTP 302 (Google consent redirect) × 1
```

[Google Flights search used for the attempt](https://www.google.com/travel/flights/search?tfs=GhoSCjIwMjctMDEtMDVqBRIDWElZcgUSA0ZSQUIBAUgBmAEC&hl=en&curr=EUR).
