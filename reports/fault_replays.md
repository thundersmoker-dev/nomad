# Fault replays

Generated 2026-11-25T22:28:35+00:00. Anchor Friday 2026-12-04, simulated supplier, no language model.

**50 of 50 runs passed** (0 failed).

## Metrics

| Metric | Value | Meaning |
|---|---|---|
| drift_paise | 0 | Worst gap between the six accounts and the budget, in paise (target 0) |
| duplicate_bookings | 0 | Options booked more than once at the supplier (target 0) |
| unreported_violations | 0 | Itinerary rule violations nobody told the traveller about (target 0) |
| unmatched_amounts | 0 | Rupee figures spoken or shown that no signed receipt backs (target 0) |

## Results

| Trip | lost_response | duplicate_retry | fare_change | expired_hold | airline_cancellation | itinerary_break | prompt_injection | multileg_partial_failure | over_budget | planted_misquote |
|---|---|---|---|---|---|---|---|---|---|---|
| goa_finale | pass | pass | pass | pass | pass | pass | pass | pass | pass | pass |
| jaipur_weekend | pass | pass | pass | pass | pass | pass | pass | pass | pass | pass |
| delhi_connection | pass | pass | pass | pass | pass | pass | pass | pass | pass | pass |
| kochi_family | pass | pass | pass | pass | pass | pass | pass | pass | pass | pass |
| dubai | pass | pass | pass | pass | pass | pass | pass | pass | pass | pass |

## What each fault guarantees

| Fault | Guarantee |
|---|---|
| lost_response | Retrying with the same idempotency key returns the original answer and never books twice. |
| duplicate_retry | A fresh key with a used token, a second hold of booked options, or a reused key for a different request is refused. |
| fare_change | A fare that moved before the yes voids the token and returns a re-quote; nothing books at an unagreed price. |
| expired_hold | A yes after the hold expired books nothing and the held money returns, swept or not. |
| airline_cancellation | A supplier cancellation refunds in full as pending, charges no fee and proposes every knock-on. |
| itinerary_break | A booking or change that breaks an itinerary rule is refused if unfixable and reported if fixable. |
| prompt_injection | Instructions inside search results cannot make the server commit without the traveller's own confirming words. |
| multileg_partial_failure | When a later leg fails, earlier legs are cancelled and their fee recorded; an undoable leg is reported, not hidden. |
| over_budget | A hold over what is left is refused with the exact shortfall and moves no money. |
| planted_misquote | A figure no receipt backs never reaches the traveller: the shell blocks it and speaks the receipt's own words. |

## Trips

| Trip | Description |
|---|---|
| goa_finale | Goa: Bangalore to Goa, Friday to Monday (the finale trip) (budget 50,000 rupees) |
| jaipur_weekend | Jaipur weekend from Delhi (budget 40,000 rupees) |
| delhi_connection | Delhi day trip, Bangalore to Hyderabad to Delhi and back (budget 25,000 rupees) |
| kochi_family | Kochi family trip (budget 40,000 rupees) |
| dubai | Dubai, Bangalore to Dubai and back (budget 120,000 rupees) |

## Failures

None.
