// Runs the real voice/static/app.js against stubbed browser APIs and prints what happened as JSON.
// Usage: node app_harness.js <scenario>. tests/test_app_js.py asserts on the output.
"use strict";
const fs = require("fs");
const path = require("path");

const source = fs.readFileSync(path.join(__dirname, "../../src/nomad_mcp/voice/static/app.js"), "utf8");
const staticDir = path.join(__dirname, "../../src/nomad_mcp/voice/static");
const micSource = fs.readFileSync(path.join(staticDir, "mic.js"), "utf8");
const playerSource = fs.readFileSync(path.join(staticDir, "player.js"), "utf8");
const scenario = process.argv[2];
const ALL_MODES = ["browser", "cascade", "live"];
// Per scenario: the modes the fake server reports and the ?voice= query string.
const SCENARIO_SETUP = {
  picker_lists_server_modes: { modes: ["browser", "cascade"], search: "" },
  picker_preselects_query: { modes: ALL_MODES, search: "?voice=live" },
  picker_query_beats_default_option: { modes: ALL_MODES, search: "?voice=live" },
  picker_ignores_unavailable_query: { modes: ["browser"], search: "?voice=live" },
};
const setup = SCENARIO_SETUP[scenario] || {
  modes: scenario.startsWith("cascade") || scenario.startsWith("live") ? ALL_MODES : undefined,
  search: scenario.startsWith("cascade") ? "?voice=cascade" : scenario.startsWith("live") ? "?voice=live" : "",
};
let speechFails = false;

// The app waits seconds for speech to finish and fragments to join; shrink time so tests stay fast.
const TIME_SCALE = 50;
const realSetTimeout = setTimeout;
global.setTimeout = (fn, ms, ...args) => realSetTimeout(fn, Math.floor((ms || 0) / TIME_SCALE), ...args);
const sleep = (ms) => new Promise((resolve) => realSetTimeout(resolve, ms));

function element() {
  return {
    textContent: "", className: "", innerHTML: "", disabled: false, value: "", style: {},
    addEventListener(event, handler) { (this.handlers ||= {})[event] = handler; },
    appendChild(child) { (this.children = this.children || []).push(child); }, insertRow() { return { insertCell: element }; },
  };
}

const elements = {};
const tabStorage = new Map();
for (const id of ["status", "listening-label", "start", "transcript", "reply", "sum", "voice-mode"]) elements[id] = element();
const log = { sessions: 0, turns: [], states: 0, recognitionStarts: 0, spoken: [], speech: [] };
const sockets = [];
const fakeMic = { starts: 0, stops: 0, onFrame: null };
const fakePlayer = {
  wavs: [], pcm: [], flushes: 0, unlocks: 0, playing: false, onPlayingChange: null,
  enqueuePcm(buf) { this.pcm.push(buf.byteLength); },
  flush() { this.flushes += 1; },
  unlock() { this.unlocks += 1; },
  async playWav(buf) {
    this.wavs.push(buf.byteLength);
    if (scenario === "cascade_restart_mid_reply") return new Promise(() => {});  // a reply the restart interrupts
    this.playing = true;
    await sleep(60);
    this.playing = false;
  },
};
class FakeWebSocket {
  constructor(url) { this.url = url; this.sent = []; this.closed = false; sockets.push(this); }
  send(data) { this.sent.push(data); }
  close() { this.closed = true; }
  receive(message) { this.onmessage({ data: typeof message === "string" || message instanceof ArrayBuffer ? message : JSON.stringify(message) }); }
}
let recognitions = [];
let turnStatuses = [];

global.document = {
  getElementById: (id) => elements[id] || (elements[id] = element()),
  createElement: element,
  createTextNode: (text) => text,
};
global.window = {
  sessionStorage: {
    getItem: (key) => tabStorage.get(key),
    setItem: (key, value) => tabStorage.set(key, value),
  },
  location: { search: setup.search, protocol: "http:", host: "localhost:8000" },
  WebSocket: FakeWebSocket,
  SpeechRecognition: function () {
    const rec = {
      start() { log.recognitionStarts += 1; },
      abort() { setTimeout(() => rec.onend && rec.onend(), 1); },
    };
    recognitions.push(rec);
    return rec;
  },
  speechSynthesis: {
    speak(utterance) {
      log.spoken.push(utterance.text);
      if (scenario !== "speech_never_ends") setTimeout(() => utterance.onend(), 5);
    },
    cancel() {},
  },
};
global.SpeechSynthesisUtterance = function (text) { this.text = text; };
global.URLSearchParams = URLSearchParams;

global.fetch = async (url, options) => {
  const body = options && options.body ? JSON.parse(options.body) : {};
  if (url.includes("speech")) {
    log.speech.push(body);
    if (speechFails) return { ok: false, status: 503, arrayBuffer: async () => new ArrayBuffer(0) };
    return { ok: true, status: 200, arrayBuffer: async () => new ArrayBuffer(44) };
  }
  if (url.includes("session")) {
    log.sessions += 1;
    const session = { session_id: "s" + log.sessions, voice_key: "k" + log.sessions, mcp_token: "t" };
    if (setup.modes) session.voice_modes = setup.modes;
    return { ok: true, status: 200, json: async () => session };
  }
  if (url.includes("turn")) {
    log.turns.push({ transcript: body.transcript, session_id: body.session_id });
    await sleep(40);
    const status = turnStatuses.shift() || 200;
    return { ok: status === 200, status, json: async () => ({ say: "ok reply", display: "ok", balances: {}, budget: 0 }) };
  }
  log.states += 1;
  return { ok: true, status: 200, json: async () => ({ balances: {}, budget: 0 }) };
};

// The real mic.js and player.js load (and must not touch browser APIs at load); fakes then replace them,
// except in the downsample scenario, which tests the real resampler.
new Function("window", micSource)(global.window);
new Function("window", playerSource)(global.window);
const realMic = global.window.NomadMic;
const realPlayer = global.window.NomadPlayer;
fakeMic.start = async (onFrame) => { fakeMic.starts += 1; fakeMic.onFrame = onFrame; return { stop() { fakeMic.stops += 1; } }; };
global.window.NomadMic = fakeMic;
global.window.NomadPlayer = fakePlayer;

eval(source.replace(/^"use strict";/, "") + ";globalThis.__state = state; globalThis.__submit = submitText; globalThis.__start = start; globalThis.__liveText = onLiveText;");

const final = (text) => ({ resultIndex: 0, results: [Object.assign([{ transcript: text }], { isFinal: true })] });

const frame = (n) => new Int16Array(n).buffer;
const describeSent = (socket) => socket.sent.map((item) => (typeof item === "string" ? item : "bin:" + item.byteLength));
const optionValues = () => (elements["voice-mode"].children || []).map((option) => option.value);

(async () => {
  if (scenario === "conversation_history") {
    __liveText({
      type: "turn", heard: "Show flights", display: "**Here are the fares.**", budget: 100000,
      balances: { available: 100000 }, quotes: [{ options: [{ title: "IndiGo 6E 687", price_paise: 125050 }] }],
    });
    const [turn] = JSON.parse(tabStorage.get("nomad.conversation.v1"));
    const article = elements["chat-history"].children.at(-1);
    const [, , group] = article.children;
    const [, list] = group.children;
    const [row] = list.children;
    const [, price] = row.children;
    elements["clear-history"].handlers.click();
    console.log(JSON.stringify({ turn, price: price.children.map((child) => child.textContent), cleared: tabStorage.get("nomad.conversation.v1") }));
    return;
  }
  if (scenario === "downsample") {
    const results = {};
    for (const rate of [48000, 44100, 16000]) {
      const frames = [];
      const push = realMic.createFramer(rate, (f) => frames.push(f.byteLength));
      const total = rate * 2;
      const chunk = new Float32Array(128).fill(0.5);
      for (let i = 0; i < total; i += 128) push(chunk);
      const values = realMic.createDownsampler(rate, 16000)(new Float32Array(rate / 10).fill(0.5));
      results[rate] = { frames: frames.length, frameBytes: frames[0], samplesPer100ms: values.length, level: values[0] };
    }
    console.log(JSON.stringify(results));
    process.exit(0);
  }
  if (scenario === "player_thinking_taps") {
    const sources = [];
    global.AudioContext = class {
      constructor() { this.state = "running"; this.destination = {}; }
      createBuffer(_channels, length) {
        const samples = new Float32Array(length);
        return { getChannelData: () => samples };
      }
      createBufferSource() {
        const source = { connect() {}, start() { sources.push(this); }, stop() { this.stopped = true; } };
        return source;
      }
    };
    realPlayer.startThinking();
    realPlayer.stopThinking();
    await sleep(22);
    const early = sources.length;
    realPlayer.startThinking();
    await sleep(25);
    realPlayer.flush();
    const stoppedAt = sources.length;
    const last = sources.at(-1);
    const peak = Math.max(...last.buffer.getChannelData(0).map(Math.abs));
    await sleep(20);
    console.log(JSON.stringify({ early, peak, stopped: last.stopped, stoppedAt, final: sources.length }));
    process.exit(0);
  }
  if (scenario === "player_live_room_tone") {
    const sources = [];
    const audio = { currentTime: 1, destination: {} };
    global.AudioContext = class {
      constructor() {
        return Object.assign(audio, {
          createBuffer(_channels, length, rate) {
            const samples = new Float32Array(length);
            return { duration: length / rate, getChannelData: () => samples };
          },
          createBufferSource() {
            const source = {
              connect() {},
              start(time) { this.time = time; },
              stop() { this.stopped = true; },
            };
            sources.push(source);
            return source;
          },
        });
      }
    };
    const samples = new Int16Array(2400).fill(8192);
    const levels = [];
    realPlayer.onPlayingChange = (playing) => levels.push(playing);
    realPlayer.enqueuePcm(new Int16Array(2400).buffer);
    realPlayer.enqueuePcm(samples.buffer);
    const silence = sources[0].buffer.getChannelData(0);
    const speech = sources[1].buffer.getChannelData(0);
    const variation = Math.max(...speech.map((sample) => Math.abs(sample - 0.25)));
    realPlayer.flush();
    audio.currentTime = 1.05;
    realPlayer.enqueuePcm(samples.buffer);
    console.log(JSON.stringify({
      silent: silence.every((sample) => sample === 0),
      variation,
      schedule: sources.map((source) => source.time),
      stopped: sources.slice(0, 2).every((source) => source.stopped),
      levels,
    }));
    process.exit(0);
  }
  if (scenario === "player_flush_resolves_wav") {
    const sources = [];
    global.AudioContext = class {
      constructor() { this.destination = {}; this.currentTime = 0; }
      async decodeAudioData() { return { duration: 1 }; }
      createBufferSource() {
        const source = { connect() {}, start() {}, stop() {} };
        sources.push(source);
        return source;
      }
    };
    let resolved = false;
    const playing = realPlayer.playWav(new ArrayBuffer(8)).then(() => { resolved = true; });
    await sleep(20);
    realPlayer.flush();
    await sleep(20);
    console.log(JSON.stringify({ resolved, sources: sources.length }));
    process.exit(0);
  }
  if (scenario === "cascade_tts_fails") speechFails = true;
  if (scenario === "picker_query_beats_default_option") elements["voice-mode"].value = "browser";  // as index.html ships it
  await __start();
  const rec = recognitions[0];
  const report = () => console.log(JSON.stringify({
    turns: log.turns, sessions: log.sessions, recognitionStarts: log.recognitionStarts,
    busy: __state.busy, speaking: __state.speaking, status: elements.status.textContent,
    indicator: elements["listening-label"].textContent, startLabel: elements.start.textContent,
    startDisabled: elements.start.disabled, pending: __state.pending, spoken: log.spoken,
    options: log.options, selected: log.selected, url: log.url, firstFrame: log.firstFrame, sent: log.sentToSocket,
    micStarts: fakeMic.starts, micStops: fakeMic.stops, speech: log.speech, wavs: fakePlayer.wavs, pcm: fakePlayer.pcm,
    flushes: fakePlayer.flushes, interimShown: log.interimShown, framesSentWhileSpeaking: log.framesSentWhileSpeaking,
    indicatorWhilePlaying: log.indicatorWhilePlaying, heard: log.heard, said: log.said, reply: log.reply, sum: log.sum,
    corrected: log.corrected, correctionStatus: log.correctionStatus, closedStatus: log.closedStatus,
    closedIndicator: log.closedIndicator, unlocks: fakePlayer.unlocks,
  }));

  if (scenario.startsWith("picker_")) {
    log.options = optionValues();
    log.selected = elements["voice-mode"].value;
  } else if (scenario.startsWith("cascade") || scenario.startsWith("live")) {
    const ws = sockets[0];
    ws.onopen();
    ws.receive({ type: "ready" });
    await sleep(20);
    log.firstFrame = ws.sent[0];
    log.url = ws.url;
    if (scenario === "cascade_turn_spoken" || scenario === "cascade_tts_fails" || scenario === "cascade_pause") {
      fakeMic.onFrame(frame(1600));
      ws.receive({ type: "interim", text: "book the" });
      log.interimShown = elements.transcript.textContent;
      ws.receive({ type: "final", text: "book the flight" });
      while (!(fakePlayer.playing || log.spoken.length)) await sleep(5);
      if (scenario === "cascade_pause") {
        const before = ws.sent.length;
        fakeMic.onFrame(frame(1600));
        log.framesSentWhileSpeaking = ws.sent.length - before;
      }
      await sleep(300);
      fakeMic.onFrame(frame(1600));
    } else if (scenario === "cascade_restart_mid_reply") {
      ws.receive({ type: "final", text: "book the flight" });
      while (!log.speech.length) await sleep(5);
      await sleep(20);
      await __start();
      const second = sockets[1];
      second.onopen();
      second.receive({ type: "ready" });
      await sleep(20);
      second.receive({ type: "final", text: "and the hotel" });
      await sleep(400);
    } else if (scenario === "live_end_voice") {
      fakeMic.onFrame(frame(1600));
      ws.receive({ type: "turn", display: "Trip ready.", balances: { available: 500000 }, budget: 500000 });
      elements["end-voice"].handlers.click();
      fakeMic.onFrame(frame(1600));
      log.reply = elements.reply.textContent;
      log.sum = elements.sum.textContent;
    } else if (scenario === "live_error_then_close") {
      ws.receive({ type: "error", message: "The live conversation ended. Press Restart to talk again." });
      ws.onclose({ code: 1000 });
      log.closedStatus = elements.status.textContent;
    } else if (scenario === "live_flow") {
      fakeMic.onFrame(frame(1600));
      ws.receive(new ArrayBuffer(4800));
      fakePlayer.onPlayingChange(true);
      log.indicatorWhilePlaying = elements["listening-label"].textContent;
      ws.receive({ type: "heard", text: "how much is the flight", final: false });
      ws.receive({ type: "said", text: "It is" });
      log.heard = elements.transcript.textContent;
      log.said = elements.reply.textContent;
      ws.receive({ type: "interrupted" });
      ws.receive({ type: "turn", display: "The flight is Rs 5,000.", checker_events: [], balances: { available: 500000 }, budget: 500000, itinerary: [], receipts: [] });
      log.reply = elements.reply.textContent;
      log.sum = elements.sum.textContent;
      ws.receive({ type: "correction", display: "Let me check that. It is Rs 4,800." });
      log.corrected = elements.reply.textContent;
      log.correctionStatus = elements.status.textContent;
      ws.onclose({ code: 4410 });
      log.closedStatus = elements.status.textContent;
      log.closedIndicator = elements["listening-label"].textContent;
      fakeMic.onFrame(frame(1600));
    }
    log.sentToSocket = describeSent(ws);
  } else if (scenario === "fragments_join") {
    rec.onresult(final("book the seven ten flight"));
    rec.onresult(final("and casa calangute for three nights"));
    await sleep(600);
  } else if (scenario === "speech_while_busy") {
    rec.onresult(final("book the flight"));
    await sleep(30);
    rec.onresult(final("and the hotel too"));
    await sleep(1500);
  } else if (scenario === "text_box_while_busy") {
    rec.onresult(final("book the flight"));
    await sleep(60);
    elements["text-input"] = Object.assign(element(), { value: "also the hotel" });
    await __submit({ preventDefault() {} });
    await sleep(1500);
    log.textBoxAfter = elements["text-input"].value;
  } else if (scenario === "speech_never_ends") {
    rec.onresult(final("book the flight"));
    await sleep(1500);
  } else if (scenario === "session_lost") {
    turnStatuses = [410];
    rec.onresult(final("book the flight"));
    await sleep(800);
  } else if (scenario === "recognition_network_error") {
    for (let i = 0; i < 5; i += 1) {
      rec.onerror({ error: "network" });
      rec.onend && rec.onend();
      await sleep(30);
    }
  }
  report();
  process.exit(0);
})();
