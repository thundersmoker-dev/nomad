Title: Just Book It, Out Loud: An MCP Travel Server Where the Agent Can't Fake a Booking

Abstract:

Plan, book, change, and cancel a whole trip in one conversation, with no tabs, no forms, and no screen. The hard part is trust. An agent that says "booked" when it has not, or reads out the wrong total, costs the traveller real money, and it sounds just as sure when it is wrong. Most designs ask the agent to check its own work. We do not trust it too. Our MCP server owns every number and every booking: prices, holds, bookings, refunds, and the remaining budget come from a double-entry ledger; each change is checked against the rest of the itinerary, and every result arrives with a server-signed receipt the agent can quote but cannot forge. It works through any MCP-capable assistant, and at the end of the trip the plan still holds together, and every rupee reconciles.

Introduction:

Most travel assistants recommend well but book nothing, hold no budget, and their totals were only as good as the model's arithmetic. A screen hides that weakness, because the traveller can see the numbers. Visually impaired travellers, and anyone driving or on the move, have no screen to check. All they have is a voice:

"IndiGo at 7:10, six thousand two hundred rupees, held for ten minutes. Say 'book the 7:10' to confirm."

That sentence is only trustworthy if every figure in it came from the system that will charge for it. Building for that is the whole project. Travelers talk to our own voice app (speech-to-text, the agent, our checker, text-to-speech), and the same server works with any MCP-capable assistant.

Problem Statement:

Fluent is not correct: Models are confident with money and unreliable with it, and a wrong figure spoken aloud is heard as true.

Every change of mind is an accounting event: Moving a hotel or dropping a flight changes what is held, committed, refundable, and lost to fees. Tracked in the conversation, the budget drifts within minutes.

A change ripples: Moving a flight by a day leaves a hotel night unused, a cab at the wrong time, and an activity before arrival. A screen shows the clash; a voice has to say it.

A retry is not a confirmation: After a timeout, an agent may book twice, or stop with a flight booked and no hotel. The guarantees must live in the server, not the prompt.

Proposed Solution:

The product has five parts, built for the way people actually travel: plans change, bookings get cancelled, and there is no screen to check.

![Figure 1](Abstract%20Figure%201.jpg)

Figure 1: The agent proposes and quotes; the server owns the itinerary and the ledger and signs every receipt. In our voice client, the checker blocks any spoken amount with no matching receipt. The example receipt, after one hotel cancellation, sums to the ₹50,000 budget.

A server that owns the numbers: Twelve typed MCP tools search and compare flights, stays and activities against the budget and a saved traveller profile (seat, meals, no red-eyes, loyalty numbers), edit the itinerary, and make, move or cancel bookings. The server computes every figure and reads back every write. Each money response includes the exact sentence to speak, so the agent reads the receipt rather than paraphrasing it, and our checker matches every amount to a receipt before it is spoken; an unmatched figure becomes "let me check that" and a fresh read-back. "Next Friday" returns as a date and weekday to confirm, amounts come in words and digits because "fifteen" and "fifty" sound alike, and booking codes are spelled phonetically ("P for Papa, Q for Quebec, 7").

Recommendations that show their working: Over-budget options stay, labelled with the shortfall. Each recommendation returns its score in parts, such as "+50, you asked for a morning departure" and "₹2,400 more than the runner-up", so the traveller can dispute a single line.

Hold, confirm, then commit: Choosing an option places a ten-minute ledger hold at the quoted price. Anything irreversible needs a single-use token and the traveller's spoken confirmation. Through MCP elicitation, where supported, the server asks the traveller directly; elsewhere, the commit must carry the traveller's exact confirming words, which the checker matches against the transcript. A changed date or amount voids the token, fares are re-priced before commit, and idempotency keys make a retry return the original booking. A multi-leg booking is all-or-nothing: if a later leg fails, earlier legs are cancelled, and any fee is recorded.

An itinerary that holds together: The server enforces itinerary rules: hotel nights match arrival and departure, connections meet minimum transfer times, activities fall inside the stay, and every time is in the right timezone. A change that breaks a rule comes back with its knock-on effects: "Moving the flight to Saturday leaves Friday's hotel night unused. Cancel it for an eight hundred rupee fee, or keep it?"

Changes, cancellations and reconciliation: The itinerary is an event log, not a transcript. A proposed change returns a diff with each line's rupee and knock-on effect, fees separate, and applies nothing until confirmed. Six accounts, Available, Held, Committed, Fees, Refund-pending and Refunded, always sum to the budget; over-budget holds are refused, and a refund cannot be spent until the supplier confirms it.

Stretch goal: per-traveller sub-accounts so shared costs settle as ledger entries, group preferences scored per traveller, confirmation emails sent only after read-back, and a phone number the traveller can simply call.

Implementation Plan:

Phase 1: Tools and Ledger (days 1–4)

Expose search, scoring, and conversion as MCP tools at a public URL any MCP-capable assistant can connect to, with each user signed in to their own account and ledger, and no model-generated price anywhere.

Fuzz the ledger with random sequences of operations; none may leave it unbalanced or over budget.

Phase 2: Booking Lifecycle (days 5–8)

Build hold, confirm, commit, move, and cancel, with tokens, idempotency keys, the event log, and itinerary rules with knock-on diffs.

Flights use Duffel's test mode, which supports real changes and cancellations with refund quotes; hotels and activities come from a labelled store of recorded real fares.

Phase 3: Break It on Purpose (days 9–12)

Replay complete trips under injected faults: a lost response, a fare change, an expired hold, an airline cancelling a booked flight, a change that breaks the itinerary, a tool result urging the agent to skip confirmation.

A checker reads the agent's replies and matches every amount to a receipt; an unmatched figure fails the run.

Run two MCP clients, one on a small open-source model, to show the public guarantees do not depend on the model.

Expected Outcomes:

A complete trip planned, booked, changed twice, and partly cancelled by voice in about ten minutes, ending on a closing statement that sums to the budget to the paisa.

At least 50 fault replays (ten fault types, five scripts), published pass or fail, failures included.

Across all replays: ₹0 budget drift, zero duplicate bookings, zero itinerary-rule violations, and every spoken amount matched to a receipt.

A full trip, with two changes of mind and one cancellation, completed in under 25 spoken turns; we will time the same task done by hand across booking sites and a budget spreadsheet and publish both.

Every deliberately planted misquote in testing is caught by the checker before it is spoken and replaced with the correct figure.

A reusable pattern for money-touching agents, giving voice-first and visually impaired users a screen's guarantees.

Conclusion:

Language models will sometimes get numbers wrong, so our design does not rely on them getting it right. Every amount the agent says must match a receipt from the server that took the money, and in our voice app a wrong figure is stopped before the traveler hears it. For now, suppliers run in test mode and no real money moves, but the ledger, the checks and the audit trail are real. Booking a trip by voice is the easy part. Changing your mind twice, cancelling a leg and still hearing an itinerary that fits together and a total that adds up is what makes an agent worth trusting with money, and that is what we are building.
