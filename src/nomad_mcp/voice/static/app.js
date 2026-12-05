"use strict";

const API_SESSION = "/api/voice/session";
const API_TURN = "/api/voice/turn";
const API_STATE = "/api/voice/state";
const API_SPEECH = "/api/voice/speech";
const API_FLIGHT_SOURCES = "/api/voice/flight-sources";
const FLIGHT_SOURCE_HELP = {
  simulated: "Recorded fares and simulated bookings.",
  serpapi: "Live Google Flights fares and simulated bookings.",
  duffel: "Duffel test fares and test bookings.",
};
const WS_PATHS = { cascade: "/api/voice/listen", live: "/api/voice/live" };
const MODE_BROWSER = "browser";
const MODE_CASCADE = "cascade";
const MODE_LIVE = "live";
const MODE_LABELS = { browser: "Browser voice", cascade: "Gemini transcribe + natural voice", live: "Gemini Live" };
const CLOSE_MESSAGES = {
  4400: "The voice server rejected the connection setup.",
  4403: "The voice session key was rejected.",
  4409: "Another voice connection is already open for this session.",
  4410: "The voice session is gone.",
  4503: "This voice mode is unavailable on the server.",
};
const RECOGNITION_LANG = "en-IN";
const RESTART_DELAY_MS = 300;
// Speech recognition ends a "final" at every pause, so fragments of one sentence arrive separately;
// waiting this long for the next fragment turns them back into one request.
const JOIN_FRAGMENTS_MS = 1200;
const FILLER_WORD = /^(?:u+h+m*|u+m+|a+h+|e+h+|e+r+m*|h+m+|m{2,}|अं|हम्म)$/iu;
// The browser sometimes never reports that it finished speaking, so every sentence gets a deadline.
const SPEAK_BASE_MS = 4000;
const SPEAK_PER_WORD_MS = 500;
const HTTP_FORBIDDEN = 403;
const HTTP_GONE = 410;
const SESSION_LOST_STATUSES = [HTTP_FORBIDDEN, HTTP_GONE];
const ERROR_SAY = "Sorry, something went wrong. Please try again.";
// Recognition errors that will not fix themselves: restarting forever would only look like listening.
const FATAL_RECOGNITION_ERRORS = {
  "not-allowed": "The microphone is blocked.",
  "service-not-allowed": "Voice recognition is not allowed here.",
  "audio-capture": "No microphone was found.",
  network: "Voice recognition needs an internet connection and cannot reach it.",
};
const BALANCE_ACCOUNTS = ["available", "held", "committed", "fees", "refund_pending", "refunded"];
const BALANCE_LABELS = {
  available: "Available", held: "Held", committed: "Committed",
  fees: "Fees", refund_pending: "Refund pending", refunded: "Refunded",
};

const el = (id) => document.getElementById(id);
const state = {
  session: null, recognition: null, running: false, speaking: false, busy: false,
  pending: [], joinTimer: null, mode: MODE_BROWSER, link: null, pickerFilled: false,
  balances: null,
};

function inr(paise) {
  const minimumFractionDigits = paise % 100 ? 2 : 0;
  return "₹" + (paise / 100).toLocaleString("en-IN", { minimumFractionDigits, maximumFractionDigits: 2 });
}

function setStatus(text) { el("status").textContent = text; }

function setIndicator(mode, label) {
  el("listening").className = "indicator " + mode;
  el("listening-label").textContent = label;
}

function refreshIndicator() {
  el("end-voice").disabled = !state.running;
  if (state.speaking) return setIndicator("speaking", "speaking");
  if (state.busy) return setIndicator("thinking", "thinking");
  if (state.running) return setIndicator("on", "listening");
  setIndicator("off", "idle");
}

function plantParam() {
  const raw = new URLSearchParams(window.location.search).get("plant");
  const n = parseInt(raw, 10);
  return Number.isInteger(n) && n > 0 ? n : null;
}

async function postJson(url, body) {
  const resp = await fetch(url, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  if (!resp.ok) {
    const error = new Error(url + " returned " + resp.status);
    error.status = resp.status;
    throw error;
  }
  return resp.json();
}

function requestedMode() {
  return new URLSearchParams(window.location.search).get("voice");
}

// Only modes the server reports are offered; a stale or unknown ?voice= falls back to the first one.
function fillModePicker(modes) {
  const picker = el("voice-mode");
  // Why not picker.value first: index.html ships a default "browser" option, which would hide ?voice= on the first fill.
  const previous = state.pickerFilled ? picker.value : (requestedMode() || picker.value);
  state.pickerFilled = true;
  picker.innerHTML = "";
  for (const mode of modes) {
    const option = document.createElement("option");
    option.value = mode;
    option.textContent = MODE_LABELS[mode] || mode;
    picker.appendChild(option);
  }
  picker.value = modes.includes(previous) ? previous : modes[0];
}

function showFlightSource() {
  const select = el("flight-source");
  const active = state.session?.flight_source;
  const next = FLIGHT_SOURCE_HELP[select.value] || "";
  const activeLabel = active && select.options && Array.from(select.options).find(option => option.value === active)?.textContent;
  el("flight-source-help").textContent = activeLabel && active !== select.value
    ? "Current session: " + activeLabel + ". The new choice starts with your next session."
    : next;
}

async function loadFlightSources() {
  const select = el("flight-source");
  if (!select.options) return;
  select.disabled = true;
  try {
    const response = await fetch(API_FLIGHT_SOURCES);
    if (!response.ok) return;
    const data = await response.json();
    for (const option of select.options) {
      option.disabled = !data.available.includes(option.value);
      if (option.disabled) option.textContent += " (not configured)";
    }
    if (!state.session && data.available.includes(data.default)) select.value = data.default;
  } catch (_) {
    // The built-in simulated choice is still available.
  } finally {
    select.disabled = false;
    showFlightSource();
  }
}

async function createSession(flightSource = el("flight-source").value) {
  const email = el("traveller-email").value.trim();
  const session = await postJson(API_SESSION, {
    plant_misquote_turn: plantParam(),
    ...(email && { email }),
    ...(flightSource && { flight_source: flightSource }),
  });
  const modes = Array.isArray(session.voice_modes) && session.voice_modes.length
    ? session.voice_modes : [MODE_BROWSER];
  state.session = session;
  if (email) el("traveller-email").readOnly = true;
  showFlightSource();
  fillModePicker(modes);
}

function credentials() {
  return { session_id: state.session.session_id, voice_key: state.session.voice_key };
}

function modeStatus() {
  return state.mode === MODE_BROWSER ? "" : "Mode: " + (MODE_LABELS[state.mode] || state.mode);
}

function renderBalances(balances, budget) {
  const table = el("balances");
  const bar = el("budget-bar");
  table.innerHTML = "";
  bar.innerHTML = "";
  let total = 0;
  for (const name of BALANCE_ACCOUNTS) {
    const value = Number((balances || {})[name] || 0);
    total += value;
    if (value > 0 && budget > 0) {
      const segment = document.createElement("span");
      segment.className = "segment " + name;
      if (segment.style) segment.style.flexGrow = value;
      bar.appendChild(segment);
    }
    if (name === "available") {
      el("available-total").textContent = inr(value);
      el("available-delta").textContent = balanceDelta(name, value);
      continue;
    }
    const row = table.insertRow();
    if (row.dataset) row.dataset.account = name;
    row.insertCell().textContent = BALANCE_LABELS[name];
    const cell = row.insertCell();
    cell.className = "amt";
    cell.textContent = inr(value);
    const change = balanceDelta(name, value);
    if (change) {
      const delta = document.createElement("span");
      delta.className = "balance-delta";
      delta.textContent = "  " + change;
      cell.appendChild(delta);
    }
  }
  const sum = el("sum");
  const matches = Number(budget) > 0 && total === Number(budget);
  if (!Number(budget)) {
    sum.className = "sum";
    sum.textContent = "Set a budget with Priya";
    return;
  }
  state.balances = { ...balances };
  sum.className = "sum " + (matches ? "ok" : "bad");
  sum.textContent = "sum " + inr(total) + " = budget " + inr(Number(budget || 0)) + (matches ? " ✓" : " ✗");
}

function balanceDelta(name, value) {
  const delta = state.balances ? value - (state.balances[name] || 0) : 0;
  return delta ? (delta > 0 ? "+" : "−") + inr(Math.abs(delta)) : "";
}

function fillList(id, lines, emptyText) {
  const list = el(id);
  list.innerHTML = "";
  if (!lines.length) {
    const li = document.createElement("li");
    li.className = "empty";
    li.textContent = emptyText;
    list.appendChild(li);
    return;
  }
  for (const line of lines) list.appendChild(line);
}

function textLine(text) {
  const li = document.createElement("li");
  li.textContent = text;
  return li;
}

function node(tag, className, text = "") {
  const element = document.createElement(tag);
  element.className = className;
  element.textContent = text;
  return element;
}

function flightLogo(booking) {
  const badge = node("span", "airline-mark", booking.origin || "✈");
  try {
    const url = new URL(booking.airline_logo);
    if (url.protocol !== "https:" || !["www.gstatic.com", "ssl.gstatic.com", "serpapi.com"].includes(url.hostname)) return badge;
    const logo = node("img", "airline-logo");
    logo.alt = "";
    logo.referrerPolicy = "no-referrer";
    logo.addEventListener("load", () => { badge.textContent = ""; badge.appendChild(logo); });
    logo.src = url.href;
  } catch (_) {
    // Recorded bookings and older sessions can have no artwork.
  }
  return badge;
}

function itineraryFlight(booking) {
  const card = node("li", "trip-item flight-ticket");
  const header = node("div", "ticket-header");
  header.appendChild(flightLogo(booking));
  header.appendChild(node("strong", "ticket-airline", [booking.airline, booking.flight_no].filter(Boolean).join(" · ") || booking.title));
  if (Number.isFinite(booking.price_paise)) header.appendChild(node("strong", "ticket-price", inr(booking.price_paise)));
  card.appendChild(header);
  const route = node("div", "ticket-route");
  for (const [code, city, time] of [[booking.origin, booking.origin_city, booking.when], [booking.destination, booking.destination_city, booking.arrives]]) {
    const airport = node("div", "ticket-airport");
    airport.appendChild(node("strong", "", code || "—"));
    airport.appendChild(node("span", "meta", city || ""));
    airport.appendChild(node("span", "meta", time || ""));
    route.appendChild(airport);
  }
  card.appendChild(route);
  const duration = Number.isFinite(booking.duration_min)
    ? [Math.floor(booking.duration_min / 60) + "h", booking.duration_min % 60 + "m"].join(" ") : "";
  const details = [duration, booking.connection_summary, booking.travel_class, booking.aircraft].filter(Boolean).join(" · ");
  if (details) card.appendChild(node("span", "meta", details));
  if (booking.reference) card.appendChild(node("span", "ticket-reference", booking.reference_label + " · " + booking.reference));
  card.appendChild(node("span", "ticket-notice", "Test booking"));
  return card;
}

function itineraryLines(itinerary) {
  const bookings = Array.isArray(itinerary) ? itinerary : (itinerary && itinerary.bookings) || [];
  return [...bookings].sort((a, b) => (a.start || "").localeCompare(b.start || "")).map((b) => {
    if (typeof b === "string") return textLine(b);
    if (b.kind === "flight" && b.origin && b.destination) return itineraryFlight(b);
    const item = document.createElement("li");
    item.className = "trip-item";
    const title = document.createElement("strong");
    title.textContent = b.title || b.id || "Booking";
    const detail = document.createElement("span");
    detail.className = "meta";
    const kind = { flight: "Flight", stay: "Stay", activity: "Activity" }[b.kind];
    detail.textContent = [kind, b.when, b.price_paise !== undefined ? inr(b.price_paise) : ""].filter(Boolean).join(" · ");
    item.appendChild(title);
    item.appendChild(detail);
    if (b.reference) item.appendChild(node("span", "ticket-reference", b.reference_label + " · " + b.reference));
    return item;
  });
}

const HISTORY_KEY = "nomad.conversation.v1";
const HISTORY_LIMIT = 60;
let historyTurns = [];
try {
  const stored = JSON.parse(window.sessionStorage?.getItem(HISTORY_KEY) || "[]");
  if (Array.isArray(stored)) historyTurns = stored.slice(-HISTORY_LIMIT);
} catch (_) {}

function appendReplyText(container, text) {
  for (const line of text.trim().split(/\n+/).filter(Boolean)) {
    const paragraph = node("p", "chat-text");
    for (const [index, part] of line.replace(/^#{1,6}\s+/, "").split(/\*\*([^*]+)\*\*/g).entries()) {
      paragraph.appendChild(index % 2 ? node("strong", "", part) : document.createTextNode(part));
    }
    container.appendChild(paragraph);
  }
}

function appendChatTurn(turn) {
  const article = node("article", "chat-turn");
  for (const [label, text] of [["You", turn.heard], ["Priya", turn.reply]]) {
    if (!text) continue;
    const bubble = node("div", label === "You" ? "chat-bubble chat-you" : "chat-bubble chat-priya");
    bubble.appendChild(node("span", "caption-label", label));
    if (label === "You") bubble.appendChild(node("p", "chat-text", text));
    else appendReplyText(bubble, text);
    article.appendChild(bubble);
  }
  for (const quote of turn.quotes) {
    const group = node("div", "quote-group");
    group.appendChild(node("h3", "", "Search results"));
    const options = node("ul", "quote-options");
    for (const option of quote.options) {
      const row = node("li", "quote-option");
      row.appendChild(node("span", "", option.title));
      const price = node("div", "quote-price");
      price.appendChild(node("strong", "", inr(option.price_paise)));
      if (turn.spendable !== null && option.price_paise > turn.spendable) {
        price.appendChild(node("span", "quote-warning", "Above available budget"));
      }
      row.appendChild(price);
      options.appendChild(row);
    }
    group.appendChild(options);
    article.appendChild(group);
  }
  el("chat-history").appendChild(article);
}

function saveHistory() {
  try { window.sessionStorage?.setItem(HISTORY_KEY, JSON.stringify(historyTurns)); } catch (_) {}
}

function renderHistory() {
  const region = el("chat-history");
  region.innerHTML = "";
  if (!historyTurns.length) region.appendChild(node("p", "history-empty", "Completed turns appear here as you talk or type."));
  for (const turn of historyTurns) appendChatTurn(turn);
  region.scrollTop = region.scrollHeight;
  el("clear-history").disabled = !historyTurns.length;
}

function recordTurn(heard, reply, data = {}) {
  const quotes = (data.quotes || []).map((quote) => ({ options: quote.options.slice(0, 30) }));
  if (!heard && !reply && !quotes.length) return;
  const region = el("chat-history");
  const follow = !historyTurns.length || region.scrollHeight - region.scrollTop - region.clientHeight < 48;
  const turn = {
    heard,
    reply,
    quotes,
    spendable: data.budget > 0 && data.balances ? (data.balances.available || 0) + (data.balances.refunded || 0) : null,
  };
  historyTurns.push(turn);
  if (historyTurns.length > HISTORY_LIMIT) {
    historyTurns.shift();
    region.firstElementChild?.remove();
  }
  if (historyTurns.length === 1) region.innerHTML = "";
  appendChatTurn(turn);
  if (follow) region.scrollTop = region.scrollHeight;
  el("clear-history").disabled = false;
  saveHistory();
}

function checkerLine(event) {
  const li = document.createElement("li");
  const blocked = event.blocked === true || event.ok === false;
  const mark = document.createElement("span");
  mark.className = blocked ? "bad-mark" : "ok-mark";
  mark.textContent = blocked ? "✗ blocked " : "✓ matched ";
  li.appendChild(mark);
  const amount = event.paise !== undefined ? inr(event.paise) : "";
  li.appendChild(document.createTextNode(amount + (event.raw ? " (" + event.raw + ")" : "")));
  return li;
}

const seenChecker = [];
const seenReceipts = new Map();

function collectReceipts(data) {
  const found = [];
  if (Array.isArray(data.receipts)) found.push(...data.receipts);
  if (data.receipt) found.push(data.receipt);
  for (const r of found) {
    if (r && r.id) seenReceipts.set(r.id, r);
  }
}

function renderReceipts() {
  const lines = [];
  for (const r of seenReceipts.values()) {
    const li = document.createElement("li");
    li.appendChild(document.createTextNode(r.id + (r.kind ? " " + r.kind : "")));
    // Only claim "verified" when the server says so; a missing flag is shown as unchecked.
    const verified = r.verified === true || (r.verified === undefined && Boolean(r.signature));
    const badge = document.createElement("span");
    badge.className = verified ? "badge" : "bad-mark";
    badge.textContent = verified ? "signature verified ✓" : " unverified";
    li.appendChild(badge);
    lines.push(li);
  }
  fillList("receipts", lines, "none yet");
}

function render(data) {
  if (data.cancellation_display) el("booking-update").textContent = data.cancellation_display;
  renderBalances(data.balances, data.budget);
  fillList("itinerary", itineraryLines(data.itinerary), "nothing booked yet");
  for (const ev of data.checker_events || []) seenChecker.push(ev);
  fillList("checker", seenChecker.slice(-8).map(checkerLine), "no amounts spoken yet");
  collectReceipts(data);
  renderReceipts();
}

function splitSentences(text) {
  return (text.match(/[^.!?]+[.!?]*/g) || [text]).map((part) => part.trim()).filter(Boolean);
}

function speakOne(sentence) {
  return new Promise((resolve) => {
    const synth = window.speechSynthesis;
    const utterance = new SpeechSynthesisUtterance(sentence);
    utterance.lang = RECOGNITION_LANG;
    let finished = false;
    const finish = () => {
      if (finished) return;
      finished = true;
      clearTimeout(deadline);
      resolve();
    };
    const words = sentence.split(/\s+/).length;
    const deadline = setTimeout(() => { synth.cancel(); finish(); }, SPEAK_BASE_MS + SPEAK_PER_WORD_MS * words);
    utterance.onend = finish;
    utterance.onerror = finish;
    synth.speak(utterance);
  });
}

// One short utterance at a time: long ones are where browsers stall.
async function speak(text) {
  if (!text || !window.speechSynthesis) return;
  for (const sentence of splitSentences(text)) await speakOne(sentence);
}

// Words are never dropped: while a reply is being produced or spoken they wait here, and
// consecutive fragments are sent as one request.
function enqueueTranscript(transcript, delayMs) {
  const text = (transcript || "").trim();
  if (!text) return;
  state.pending.push(text);
  clearTimeout(state.joinTimer);
  state.joinTimer = setTimeout(flushPending, delayMs);
}

function flushPending() {
  if (state.busy || !state.pending.length) return;
  const text = state.pending.join(" ");
  state.pending = [];
  const words = text.split(/[\s.,…!?-]+/u).filter(Boolean);
  if (words.length && words.every(word => FILLER_WORD.test(word))) return;
  handleTranscript(text);
}

async function fetchApprovedSpeech() {
  const resp = await fetch(API_SPEECH, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(credentials()),
  });
  if (!resp.ok) throw new Error("speech returned " + resp.status);
  return resp.arrayBuffer();
}

// The server voices only the reply the checker approved, so a failed turn's error text is never fetched.
async function speakReply(reply, approved) {
  if (state.mode === MODE_CASCADE && approved) {
    try {
      await window.NomadPlayer.playWav(await fetchApprovedSpeech());
      return;
    } catch (err) {
      setStatus("Natural voice unavailable (" + err.message + "); using the browser voice.");
    }
  }
  await speak(reply);
}

async function sendTurn(text) {
  try {
    return await postJson(API_TURN, { ...credentials(), transcript: text });
  } catch (err) {
    if (!SESSION_LOST_STATUSES.includes(err.status)) throw err;
    // The server restarted or was asleep: its memory of this session is gone, so start a new one.
    await createSession(state.session.flight_source);
    return postJson(API_TURN, { ...credentials(), transcript: text });
  }
}

async function handleTranscript(text) {
  if (!state.session) return;
  el("transcript").textContent = text;
  state.busy = true;
  refreshIndicator();
  window.NomadPlayer?.startThinking?.();
  let reply = ERROR_SAY;
  let approved = false;
  try {
    const data = await sendTurn(text);
    reply = data.say;
    approved = true;
    el("reply").textContent = data.display || data.say || "";
    recordTurn(text, data.display || data.say || "", data);
    render(data);
    if (data.end_voice) {
      endVoice(data.say);
      return;
    }
    setStatus(modeStatus());
  } catch (err) {
    setStatus("Error: " + err.message);
    el("reply").textContent = ERROR_SAY;
    recordTurn(text, ERROR_SAY);
  } finally {
    window.NomadPlayer?.stopThinking?.();
    if (state.mode === MODE_LIVE) {
      state.busy = false;
      refreshIndicator();
    }
  }
  if (state.mode === MODE_LIVE) return;
  state.speaking = true;
  stopRecognition();
  setMicPaused(true);
  refreshIndicator();
  try {
    await speakReply(reply, approved);
  } finally {
    state.speaking = false;
    state.busy = false;
    setMicPaused(false);
    startRecognition();
    refreshIndicator();
    flushPending();
  }
}

function wsUrl(path) {
  const secure = window.location.protocol === "https:";
  return (secure ? "wss://" : "ws://") + window.location.host + path;
}

// While a cascade reply is spoken the mic must not hear it, so audio stops and Gemini is told to finish.
function setMicPaused(paused) {
  const link = state.link;
  if (!link || state.mode !== MODE_CASCADE || link.paused === paused) return;
  link.paused = paused;
  if (paused && link.ready) link.socket.send(JSON.stringify({ type: "pause" }));
}

function forwardFrame(link, frame) {
  if (state.link !== link || link.paused) return;
  link.socket.send(frame);
}

async function startLinkMic(link) {
  try {
    const mic = await window.NomadMic.start((frame) => forwardFrame(link, frame));
    if (state.link === link) link.mic = mic; else mic.stop();
  } catch (err) {
    failLink(link, "Microphone unavailable: " + err.message + ".");
  }
}

function closeLink() {
  window.NomadPlayer?.stopThinking?.();
  const link = state.link;
  state.link = null;
  if (!link) return;
  if (link.mic) link.mic.stop();
  window.speechSynthesis?.cancel();
  try { link.socket.close(); } catch (_) { /* already closed */ }
  if (window.NomadPlayer) window.NomadPlayer.flush();
}

function endVoice(farewell = "") {
  state.running = false;
  state.speaking = false;
  state.busy = false;
  clearTimeout(state.joinTimer);
  state.pending = [];
  stopRecognition();
  state.recognition = null;
  closeLink();
  window.speechSynthesis?.cancel();
  if (farewell) {
    el("reply").textContent = farewell;
    if (state.mode !== MODE_LIVE && window.speechSynthesis) void speakOne(farewell);
  }
  setStatus("Voice session ended. Your itinerary is still here.");
  el("start").textContent = "Start new session";
  refreshIndicator();
}

function failLink(link, message) {
  if (state.link !== link) return;
  closeLink();
  state.running = false;
  state.speaking = false;
  setStatus(message + " Press Restart.");
  el("browser-fallback").hidden = false;
  refreshIndicator();
}

function resumeBrowserVoice() {
  el("browser-fallback").hidden = true;
  el("voice-mode").value = MODE_BROWSER;
  state.mode = MODE_BROWSER;
  state.running = true;
  setStatus("Browser voice is ready. Your trip is still here.");
  setupRecognition();
  startRecognition();
  refreshIndicator();
}

function onLiveText(message) {
  if (message.type === "heard") {
    if (!message.final) window.NomadPlayer?.stopThinking?.();
    el("transcript").textContent = message.text;
  }
  else if (message.type === "said") {
    window.NomadPlayer?.stopThinking?.();
    el("reply").textContent = message.text;
  }
  else if (message.type === "interrupted") {
    window.NomadPlayer.flush();
    window.speechSynthesis?.cancel();
  }
  else if (message.type === "action" || message.type === "thinking") {
    if (message.text) setStatus(message.text);
    if (!state.speaking) {
      window.NomadPlayer?.startThinking?.();
      setIndicator("thinking", "thinking");
    }
  }
  else if (message.type === "delivery") {
    // Gemini Live owns spoken output in this mode. Keep server delivery updates visual
    // so a browser TTS voice never overlaps Gemini's voice.
    el("reply").textContent = message.text;
    setStatus(message.text);
    recordTurn("", message.text);
  }
  else if (message.type === "end_voice") endVoice(message.text);
  else if (message.type === "cancellation_speech" || message.type === "budget_ack") {
    el("reply").textContent = message.text;
    recordTurn("", message.text);
    // These are server-side safety acknowledgements. In Live mode Gemini remains
    // the only voice, while the same text is still visible and saved in chat history.
  }
  else if (message.type === "turn") {
    window.NomadPlayer?.stopThinking?.();
    const display = message.checked_display ?? message.display ?? "";
    el("reply").textContent = display;
    recordTurn(message.heard || "", display, message);
    render(message);
    setStatus("");
    refreshIndicator();
  } else if (message.type === "correction") {
    el("reply").textContent = message.display || "";
    setStatus("A figure was corrected by the checker.");
  }
}

function onCascadeText(message) {
  if (message.type === "interim") el("transcript").textContent = message.text;
  else if (message.type === "final") enqueueTranscript(message.text, JOIN_FRAGMENTS_MS);
}

function onLinkMessage(link, event) {
  if (state.link !== link) return;
  if (typeof event.data !== "string") {
    if (state.mode === MODE_LIVE) window.NomadPlayer.enqueuePcm(event.data);
    return;
  }
  let message;
  try { message = JSON.parse(event.data); } catch (_) { return setStatus("Voice server sent an unreadable message."); }
  if (message.type === "ready") {
    link.ready = true;
    startLinkMic(link);
  } else if (message.type === "error") {
    window.NomadPlayer?.stopThinking?.();
    if (state.link === link) link.lastError = message.message;
    setStatus("Voice error: " + message.message);
  } else if (state.mode === MODE_LIVE) onLiveText(message);
  else onCascadeText(message);
}

function openLink(mode) {
  const socket = new window.WebSocket(wsUrl(WS_PATHS[mode]));
  const link = { socket, mic: null, ready: false, paused: false, lastError: null };
  state.link = link;
  socket.binaryType = "arraybuffer";
  socket.onopen = () => socket.send(JSON.stringify(credentials()));
  socket.onmessage = (event) => onLinkMessage(link, event);
  socket.onerror = () => {};  // a close event always follows and carries the code
  socket.onclose = (event) => failLink(link, CLOSE_MESSAGES[event.code] || link.lastError || "The voice connection closed.");
}

if (window.NomadPlayer) {
  window.NomadPlayer.onPlayingChange = (playing) => {
    if (state.mode !== MODE_LIVE) return;
    state.speaking = playing;
    refreshIndicator();
  };
}

function startRecognition() {
  if (!state.running || !state.recognition || state.speaking) return;
  try { state.recognition.start(); } catch (_) { /* already started */ }
}

function stopRecognition() {
  if (state.recognition) {
    try { state.recognition.abort(); } catch (_) { /* not running */ }
  }
}

function setupRecognition() {
  const Ctor = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!Ctor) {
    setStatus("Speech recognition unavailable in this browser. Use the text box.");
    return;
  }
  const rec = new Ctor();
  rec.lang = RECOGNITION_LANG;
  rec.continuous = true;
  rec.interimResults = true;
  rec.onresult = (event) => {
    if (state.recognition !== rec || !state.running) return;
    for (let i = event.resultIndex; i < event.results.length; i++) {
      const result = event.results[i];
      if (result.isFinal) enqueueTranscript(result[0].transcript, JOIN_FRAGMENTS_MS);
      else el("transcript").textContent = result[0].transcript;
    }
  };
  rec.onend = () => { if (state.running && !state.speaking && !state.busy) setTimeout(startRecognition, RESTART_DELAY_MS); };
  rec.onerror = (e) => {
    const reason = FATAL_RECOGNITION_ERRORS[e.error];
    if (!reason || !state.running) return;
    state.running = false;
    stopRecognition();
    const message = reason + " Use the text box.";
    setStatus(message);
    refreshIndicator();
    speak(message);
  };
  state.recognition = rec;
}

async function start() {
  const email = el("traveller-email");
  if (email.required && !email.reportValidity()) return;
  el("start").disabled = true;
  if (window.NomadPlayer) window.NomadPlayer.unlock();
  try {
    await createSession();
  } catch (err) {
    setStatus("Could not start session: " + err.message);
    el("start").disabled = false;
    return;
  }
  stopRecognition();
  closeLink();
  // closeLink flushes playback; a turn stuck on the old link must not keep the new session queueing forever.
  clearTimeout(state.joinTimer);
  state.pending = [];
  state.balances = null;
  el("booking-update").textContent = "";
  seenChecker.length = 0;
  seenReceipts.clear();
  state.busy = false;
  state.mode = el("voice-mode").value;
  el("browser-fallback").hidden = true;
  state.speaking = false;
  state.running = true;
  if (state.mode === MODE_BROWSER) {
    setupRecognition();
    if (email.value) {
      const greeting = "Hi, I'm Priya from Nomad. Where would you like to go?";
      el("reply").textContent = greeting;
      state.speaking = true;
      void speak(greeting).finally(() => {
        state.speaking = false;
        startRecognition();
        refreshIndicator();
      });
    } else startRecognition();
  } else {
    state.recognition = null;
    openLink(state.mode);
    setStatus(modeStatus());
  }
  refreshIndicator();
  el("start").textContent = "Restart";
  el("start").disabled = false;
  try {
    render(await postJson(API_STATE, {
      session_id: state.session.session_id, voice_key: state.session.voice_key,
    }));
  } catch (_) { renderBalances({}, 0); }
}

async function submitText(event) {
  event.preventDefault();
  const input = el("text-input");
  const value = input.value;
  if (!state.session) {
    const email = el("traveller-email");
    if (email.required && !email.reportValidity()) return;
    try { await createSession(); } catch (err) { return setStatus("Could not start session: " + err.message); }
  }
  input.value = "";  // only now: the words are safely queued, not lost
  enqueueTranscript(value, 0);
}

el("start").addEventListener("click", start);
el("end-voice").addEventListener("click", () => endVoice());
el("flight-source").addEventListener("change", showFlightSource);
void loadFlightSources();
el("browser-fallback").addEventListener("click", resumeBrowserVoice);
el("text-form").addEventListener("submit", submitText);
el("clear-history").addEventListener("click", () => {
  historyTurns = [];
  saveHistory();
  renderHistory();
});
renderHistory();
renderBalances({}, 0);
fillList("itinerary", [], "nothing booked yet");
fillList("checker", [], "no amounts spoken yet");
fillList("receipts", [], "none yet");
