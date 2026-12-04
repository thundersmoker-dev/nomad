# nomad-mcp

A voice travel agent that can plan, book, change and cancel a trip without ever being trusted with money.
The language model proposes and talks. A server it cannot edit owns the budget ledger, computes every
figure, and signs a receipt for every amount. A checker blocks any spoken rupee figure that no receipt backs.

Everything runs free: suppliers are simulated (recorded fares), and with no API keys at all a deterministic
`rules` agent drives the whole demo. The server and the typed text box work offline; spoken input uses the
browser's speech recognition, which in Chrome and Edge needs an internet connection.

## Quickstart (2 minutes)

```bash
./scripts/run_local.sh          # macOS / Linux; installs uv if missing, creates .env, syncs, starts the server
# Windows: powershell -ExecutionPolicy Bypass -File scripts\run_local.ps1
```

Open http://localhost:8000 in Chrome or Edge (voice needs the Web Speech API; in Firefox use the text box),
press **Start**, and talk. No keys needed. Add `GEMINI_API_KEY` (free, https://aistudio.google.com/apikey) to
`.env` to use a real model instead of the `rules` agent; if the model or its quota fails mid-demo the built-in
`rules` agent answers that turn and says so. Free hosting options and the HTTPS-for-microphone rule
are in [docs/DEPLOY.md](docs/DEPLOY.md).

## The finale script

Budget 50,000 rupees, Bangalore to Goa. "F" is the first Friday strictly after today. Every row sums to 50,000.

| Say | available | held | committed | fees | refund pending | refunded |
|---|---|---|---|---|---|---|
| "Plan Goa, Friday to Monday, budget fifty thousand" | 50,000 | 0 | 0 | 0 | 0 | 0 |
| "Book the 7:10 flight, Casa Calangute for three nights and kayaking on Sunday" then "Yes, book it" | 29,300 | 0 | 20,700 | 0 | 0 | 0 |
| "Make it the beach-facing hotel" then "Yes, book it" | 12,800 | 0 | 25,200 | 500 | 11,500 | 0 |
| "Move my flight to Saturday" then "Yes, do it" | 5,800 | 0 | 26,000 | 1,200 | 17,000 | 0 |
| (server asks about Friday's unused hotel night) "Cancel it" | 5,800 | 0 | 20,500 | 2,000 | 21,700 | 0 |
| "Drop the kayaking" then "Yes, do it" | 5,800 | 0 | 18,000 | 2,300 | 23,900 | 0 |
| "What's my total?" | "Eighteen thousand rupees committed, two thousand three hundred rupees in fees, twenty-three thousand nine hundred rupees on its way back, five thousand eight hundred rupees unspent. That's your fifty thousand rupees." | | | | | |

The phrases above are the ones the keyless `rules` agent understands. A Gemini or OpenAI-compatible agent
understands free-form speech. To show the safety net on stage, open `http://localhost:8000/?plant=3`: on the third
reply containing an amount the shell inflates a figure by 1,000 rupees, the checker blocks it, and the
traveller hears "Let me check that." followed by the receipt's own sentence.

## Architecture

```
 traveller (mic / text box)
        |  words
        v
 +--------------------+  trusted utterance   +--------------------------------------------+
 | voice shell        |--------------------->| sessions: trusted utterances (only the      |
 | (our code)         |                      | shell and MCP elicitation can write these)  |
 |  - records speech  |                      +--------------------------------------------+
 |  - runs the agent  |   MCP over HTTP (/mcp, Bearer session token)
 |  - runs the checker|        |
 +----+----------+----+        v
      |          |   +--------------------+     +-----------------------------------------+
      |          |   | untrusted agent    |---->| nomad-mcp server (twelve typed tools)   |
      |          |   | gemini | openai    |     |  BookingService composes:               |
      |          |   | compat | rules     |<----|   ledger  (double entry, six accounts)  |
      |          |   +--------------------+ say |   suppliers (simulated / Duffel test)   |
      |          |                          +   |   itinerary rules + knock-ons           |
      |          |                       receipt|   receipts (Ed25519 signed)             |
      |          v                              +-----------------------------------------+
      |   checker: every rupee figure in the reply must match a receipt amount
      |            unmatched -> "Let me check that." + the latest receipt's sentence
      v
 what is spoken + projector UI (balances, "sum = budget", itinerary, checker log, receipt signatures)
```

- **The agent never computes money.** Every money response carries `say` (words) and `display` (digits) plus a
  signed receipt; the agent reads `say` verbatim.
- **Confirmation is trust-gated.** `commit` and `apply_change` need a single-use token and a confirmation that
  quotes a real, later, plain "yes" written by the voice shell (or MCP elicitation): a short yes such as
  "yes, book it", never "yes, and also show me hotels". One yes is spent on one action, and it confirms
  nothing while two actions are waiting. Text inside tool results can never confirm anything. Missing
  confirmation fails closed with `CONFIRMATION_REQUIRED`.
- **The budget is the traveller's.** `update_profile` only sets an amount the traveller just said out loud.
- **One booking hold per trip.** Its confirmation names the items. Saying "no" releases the hold,
  and retrying with the original idempotency key returns the same hold.
- **The ledger cannot drift.** Six accounts (`available, held, committed, fees, refund_pending, refunded`) plus the
  off-book `external`; the books must sum to the budget and none may go negative after every write.
- **Idempotent writes.** Retrying a lost response with the same key returns the original result and never books twice.
- **Fix-ups, not surprises.** Changing a flight surfaces knock-ons (an unused hotel night) as already-proposed changes.

Code map: `src/nomad_mcp/` has `ledger.py`, `booking.py` (the only module that composes everything), `server.py`
(MCP tools), `app.py` (Starlette: `/mcp`, `/api/voice/*`, UI at `/`, `/healthz`, `/.well-known/nomad-receipt-key`),
`itinerary.py`, `recommend.py`, `receipts.py`, `suppliers/`, `voice/` (agent, shell, checker, static UI) and `faults/`.
The authoritative contract is [SPEC.md](SPEC.md).

## Connect an MCP client (Claude, ChatGPT, anything)

The server speaks streamable HTTP MCP at `/mcp` and exposes exactly these twelve tools: `search_flights`,
`search_stays`, `search_activities`, `recommend`, `get_profile`, `update_profile`, `get_itinerary`, `hold`,
`commit`, `propose_change`, `apply_change`, `reconcile`.

- Claude Code: `claude mcp add --transport http nomad http://localhost:8000/mcp`
- Claude Desktop / claude.ai (custom connector) and ChatGPT (developer-mode connector): these need an HTTPS URL, so
  deploy (docs/DEPLOY.md) or run `cloudflared tunnel --url http://localhost:8000`, then add `https://<host>/mcp`.
- Any other client: point it at `/mcp` over streamable HTTP.

Without a bearer token, connect with the standard `initialize` handshake so the server can issue an
`Mcp-Session-Id` and keep the same trip across tool calls. Clients that auto-negotiate can fall back to this
handshake. For a client pinned to stateless mode, create a session with `POST /api/voice/session` and pass its
`mcp_token` as an `Authorization: Bearer` header. A new trip starts with a zero budget, so call
`update_profile(budget_inr=50000)` before placing a hold. Because a general chat client has no trusted voice shell, a
confirmation works through MCP elicitation if the client supports it; otherwise commits return
`CONFIRMATION_REQUIRED`. Set `ALLOW_UNVERIFIED_CONFIRMATION=true` only for demos with such a client; receipts then
say `(confirmation: unverified)`.

Verify a receipt yourself: the Ed25519 public key (base64, raw 32 bytes) is at `/.well-known/nomad-receipt-key`.

## Environment variables

Copy `.env.example` to `.env` (the run script does it for you). All are optional.

| Variable | Meaning |
|---|---|
| `AGENT` | `gemini`, `openai_compat` or `rules`. Empty: gemini if `GEMINI_API_KEY` is set, else rules |
| `GEMINI_API_KEY`, `GEMINI_MODEL` | free key from aistudio.google.com/apikey; default model `gemini-3.5-flash-lite` (the 2.5 models are closed to new keys) |
| `OPENAI_COMPAT_BASE_URL`, `_API_KEY`, `_MODEL` | Groq (`https://api.groq.com/openai/v1`) or Ollama (`http://localhost:11434/v1`) |
| `FLIGHTS_SOURCE`, `SERPAPI_KEY`, `DUFFEL_TOKEN` | `auto` defaults to live SerpApi fares when a key is configured, otherwise `simulated`. Choose `simulated` for the scripted finale or `duffel` with a test-mode token. |
| `RECEIPT_SIGNING_KEY` | base64 of 32 random bytes; empty generates an ephemeral key at startup |
| `DATABASE_PATH` | SQLite file, default `./nomad.db` |
| `HOLD_MINUTES` | hold lifetime, default 10 |
| `ALLOW_UNVERIFIED_CONFIRMATION` | default false; see above |
| `PLANT_MISQUOTE_TURN` | demo fault: inflate the figure on the n-th amount-bearing reply |
| `PORT` | listen port (default 8000); `run_local.sh` reads it from `.env`. The assistant reaches `/mcp` over loopback on the port actually served |
| `PUBLIC_BASE_URL` | informational only; leave empty |
| `BREVO_API_KEY`, `BREVO_SENDER_EMAIL` | HTTPS itinerary delivery via Brevo. Set both to prefer Brevo. Use a verified sender. |
| `GMAIL_USER`, `GMAIL_APP_PASSWORD` | Gmail SMTP for local or SMTP-enabled deployments. |

SerpApi searches accept airport codes and look up unfamiliar city names through Google Flights
autocomplete. If several airports match, choose an airport code before retrying. Airport time zones
for routes outside the demo catalogue come from [airportsdata](https://github.com/mborsetti/airportsdata).

### Email on Render Free

1. In Brevo, open **Settings → Senders, Domains, IPs → Senders**. Add and verify a sender named Nomad.
2. Open **Settings → SMTP & API → API Keys & MCP** and generate a standard API key with transactional email send access.
3. In Render, open the Nomad service’s **Environment**, set `BREVO_API_KEY` and `BREVO_SENDER_EMAIL`, then deploy.
4. Start a session with your test recipient address and make a simulated booking. Say “The itinerary looks good,”
   then “Send my itinerary.” Check that the message and confirmation attachments arrived.

## Tests and the fault report

```bash
uv run pytest -q                    # unit, property (hypothesis), MCP over a real HTTP server, finale cell-for-cell
uv run python -m nomad_mcp.faults   # 10 fault types x 5 trips = 50 replays; exits non-zero on any failure
```

The fault run writes `reports/fault_replays.md` and `reports/fault_replays.json`. Fault types: lost response,
duplicate retry, fare change, expired hold, airline cancellation, itinerary break, prompt injection, multi-leg
partial failure, over-budget, planted misquote. The metrics it asserts are zero rupee drift, zero duplicate
bookings, zero unreported rule violations and every spoken amount matched to a receipt.

## Docker

```bash
docker build -t nomad-mcp . && docker run -p 8000:8000 nomad-mcp
```

Suppliers are simulated; no real money moves. The ledger, checks, and audit trail are real.
