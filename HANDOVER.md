# nomad-mcp: handover

State as of 2026-11-27. SPEC.md has the full design and README.md has the user guide. This file
covers what exists now, how to run and test it, and what is still open.

## What it is

A voice travel agent for the SEED demo "Just Book It, Out Loud". The traveller plans, books,
changes their mind and cancels out loud, and every rupee reconciles against the stated budget
(₹50,000 in the finale). The language model only proposes and talks. A server it cannot edit
keeps the ledger, signs a receipt for every money event, and checks every spoken rupee figure
against those receipts.

## Problem statement (the hackathon brief, verbatim)

Planning a trip means juggling flight websites, hotel platforms, maps and a spreadsheet. Build a travel application with an MCP server, so someone can plan and run a whole trip through any AI agent without ever opening the app. The agent searches and compares flights, stays and activities against a budget and whatever preferences it has been given. It recommends options and says why one beats another. It builds itineraries, changes them, and makes, moves or cancels the bookings. Every one of those actions goes through MCP against the application's own data and APIs, and gets checked there. Stretch goal: split costs between travellers, handle group preferences, and email the confirmations.

Finale A judge plans and books a trip out loud in ten minutes, changes their mind twice and cancels something at the end. Every rupee has to reconcile against the stated budget, and nobody touches a screen.

## Our submitted SEED abstract (verbatim)

Copied word for word from the abstract as submitted; only blank lines were added so Markdown keeps each line separate, and Figure 1 is embedded at its caption.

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

![Figure 1](docs/figure1.jpg)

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

## Run it

```bash
cd ~/Desktop/nomad-mcp && ./scripts/run_local.sh      # Windows: scripts\run_local.ps1
```

Then open http://localhost:8000 in Chrome or Edge and press **Start**.

`run_local.sh` installs uv if it's missing, syncs the dependencies, and copies `.env.example` to
`.env` the first time. It also unsets `GOOGLE_GEMINI_BASE_URL` and an exported
`GEMINI_API_KEY`, because a shell proxy or another tool's key would otherwise override the
demo's own key.

Tests: `uv run pytest -q` (1,028 pass; the JS tests need `node`).

## Keys (`.env`, never commit it)

| Variable | What it is for | Where to get it |
|---|---|---|
| `GEMINI_API_KEY` | text agent, plus both Gemini voice modes | aistudio.google.com/apikey (free) |
| `DUFFEL_TOKEN` | `FLIGHTS_SOURCE=duffel`; must start with `duffel_test_` | duffel.com, test mode |
| `SERPAPI_KEY` | `FLIGHTS_SOURCE=serpapi` | serpapi.com (free: 250 searches/month) |
| `RECEIPT_SIGNING_KEY` | keeps receipts verifiable across restarts | `python -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())"` |

With no keys at all, the rules agent still runs the whole finale.

## Voice modes

Choose one with the picker in the header, or open `/?voice=browser`, `/?voice=cascade` or
`/?voice=live`. The choice takes effect on Start or Restart. The page only offers cascade and
live when `GEMINI_API_KEY` is set.

| Mode | Listening | Thinking | Voice | Checker |
|---|---|---|---|---|
| `browser` (default) | Chrome Web Speech | text agent (`GEMINI_MODEL`) | browser speechSynthesis | blocks unbacked figures **before** they are spoken |
| `cascade` | `gemini-3.5-transcribe-live` | same text agent | `gemini-3.8-flash-lite-tts` (natural); falls back to the browser voice | same: blocks **before** speaking |
| `live` | `gemini-3.8-live` | same model, using the server's MCP tools | native Live audio, with barge-in | runs **after** each spoken turn; flags the bad figure, speaks the receipt's sentence, tells the model |

How they work:

- **The key stays on the server.** The browser streams 16 kHz PCM16 to `/api/voice/listen`
  (cascade) or `/api/voice/live` (live), and the server relays it to Google. All Gemini audio
  calls use API version `v1beta`; `v1` rejects speech settings and Live connections.
- **`POST /api/voice/speech` takes no text from the client.** It voices only the session's
  last checker-approved reply, so it cannot be used to speak a figure the checker never saw.
- **The live trust gate.** The traveller's words are recorded as a trusted utterance on the
  server before any tool call in that turn runs. The server waits for the transcript to stop
  changing for 0.5 s, so a quick "yes... no" is recorded whole. A booking still needs the
  traveller's own "yes". Tools are declared `BLOCKING`, so the model hears the real price
  before it speaks.
- **One live socket per session.** A second one replaces the first, closing it with code
  4409, so Restart always works.
- **Code:** `src/nomad_mcp/voice/audio.py` (TTS and transcription adapters, the listen relay),
  `voice/live.py` (the Live bridge), `voice/routes.py`, and
  `voice/static/{mic.js,player.js,app.js}`.

## Flight sources (`FLIGHTS_SOURCE`)

Stays and activities are always simulated.

| Source | Data | Booking | Use it for |
|---|---|---|---|
| `simulated` (default) | recorded fares | simulated | **the stage finale.** It's the only source that reproduces the exact ₹50,000 table in SPEC.md (`tests/test_finale.py`) |
| `duffel` | Duffel test mode: fake airlines ("Duffel Airways"), foreign currency at fixed INR rates | Duffel test orders | showing a real supplier API |
| `serpapi` | **live Google Flights: IndiGo, Air India Express and others at today's rupee fares** | simulated locally; change ₹700 and cancel ₹1,500 fees are *assumed* and labelled on each option | realistic searches |

How SerpApi works (`suppliers/serpapi.py`):

- It keeps nonstop flights only and caches each route and day for 15 minutes, which is longer
  than a hold, to save the free quota.
- An offer with no price (sold out) is skipped and logged.
- Option ids carry the route and date, so `get` works after a restart.
- It does not search Goa's second airport, Mopa (GOX); only Dabolim (GOI).
- **`.env` is set to `serpapi` right now. Switch it back to `simulated` before the stage run.**

## Places

`suppliers/data/places.json` lists the cities the agent can search: Bengaluru, Goa, Delhi,
Jaipur, Hyderabad, Kochi, Dubai, Mumbai, Chennai, Kolkata, Pune and Ahmedabad. Asking for any
other city returns an error that names the cities it can search, so the model tells the
traveller instead of retrying until it hits its tool limit. The simulated catalogue only has
fares for the five SPEC trips.

## How to test each piece

1. **Finale (exact numbers):** `FLIGHTS_SOURCE=simulated`, browser mode, then the script in
   README "The finale script". The balance bar must read `sum = budget ✓` on every turn.
2. **Misquote checker:** open `/?plant=2`. The shell inflates the second reply that contains an
   amount, the checker log shows `✗ blocked`, and the reply becomes the receipt's own sentence.
3. **Cascade:** open `/?voice=cascade` and speak. Interim text appears while you talk, the reply
   is spoken in the Kore voice, and checker events appear as in browser mode.
4. **Live:** open `/?voice=live`, then talk and interrupt it mid-sentence. Say "hold the cheapest
   flight", then "yes". It books only after your spoken yes.
5. **Scripted end-to-end, no microphone:** the scratch script used on 2026-11-27 synthesised the
   traveller with Gemini TTS and streamed it into both sockets. Both modes passed with real
   Gemini and real SerpApi fares; in live mode it held and booked IX 1386 for ₹4,272 after the
   spoken "Yes", and the ledger summed to ₹50,000. To repeat it, drive the sockets as
   `tests/voice_harness.py` does.

## Known limits and open items

- **The new mic and player are not yet tested in a real browser.** Only their resampler and
  framer have unit tests, under node. Try cascade and live in Chrome before the demo, and check
  microphone permission and echo cancellation on the projector laptop.
- **Live checks figures after speaking.** Native audio is spoken before the transcript arrives,
  so a wrong figure is heard and then corrected. Use browser or cascade mode when the point is
  that a figure is blocked before anyone hears it. The `?plant=` misquote demo does not apply to
  live mode.
- **The text agent places holds too early.** In cascade on 2026-11-27, "Plan a Goa trip... budget
  fifty thousand" made it hold ₹24,800 straight away, and it replied only "Say yes to book it,
  or no to leave it." without saying what was held. The system prompt (`voice/prompts.py`)
  needs to say: search and propose first, hold only when asked, and always name what is held.
- **The flight list is miscounted.** It said "I found 4 flights" and then read out 3
  (`speech.py` / search summary).
- **Live sessions are long but not endless.** Google drops a connection after about 10 minutes.
  The server resumes it with a session-resumption handle, gives up after 3 failed attempts, and
  then shows an error; press Restart.
- **Free-tier quotas.** SerpApi allows 250 searches a month. Google may use free-tier Live and TTS
  traffic to improve its products, so don't speak real personal data into it.
- **`audioop` is deprecated.** Only the scratch test script used it; the app resamples in the
  browser, so nothing in `src/` depends on it.
- **No git history.** The folder is not a repository. If one is created, keep `.env` and
  `nomad.db*` out of it.

## Where things are

```
src/nomad_mcp/
  booking.py, ledger.py, receipts.py, sessions.py   money rules, ledger, signed receipts, trusted utterances
  server.py                                         the MCP tools (FastMCP, /mcp)
  suppliers/  simulated.py duffel.py serpapi.py composite.py places.py data/*.json
  voice/      shell.py (checker gate) agent.py (rules / Gemini / fallback) checker.py prompts.py
              audio.py live.py routes.py static/
tests/        one file per module; voice_harness.py has the fake Gemini, toolbox and websocket helpers
SPEC.md       the design, including the finale table every test asserts
```
