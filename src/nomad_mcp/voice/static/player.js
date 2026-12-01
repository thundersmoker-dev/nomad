"use strict";
// Audio playback: raw PCM16 mono 24 kHz chunks scheduled back to back (live), and whole WAV replies (cascade).
(function () {
  const PCM_RATE = 24000;
  const INT16_SCALE = 32768;
  const ROOM_TONE_LEVEL = 0.003; // peak level before filtering and the speech envelope
  const THINKING_DELAY_MS = 550;
  const KEY_TAP_LEVEL = 0.012;
  let ctx = null;
  let nextTime = 0;
  let roomTone = 0;
  let speechEnvelope = 0;
  const active = new Set();
  let thinkingTimer = null;
  let keyTap = null;

  function context() {
    if (!ctx) ctx = new AudioContext({ sampleRate: PCM_RATE });
    return ctx;
  }

  function notify() {
    if (typeof player.onPlayingChange === "function") player.onPlayingChange(active.size > 0);
  }

  function track(source) {
    active.add(source);
    source.onended = () => { active.delete(source); notify(); };
    notify();
  }

  function enqueuePcm(arrayBuffer) {
    if (!(arrayBuffer instanceof ArrayBuffer)) throw new Error("enqueuePcm needs an ArrayBuffer");
    const samples = new Int16Array(arrayBuffer, 0, Math.floor(arrayBuffer.byteLength / 2));
    if (!samples.length) return;
    stopThinking();
    const audio = context();
    const buffer = audio.createBuffer(1, samples.length, PCM_RATE);
    const channel = buffer.getChannelData(0);
    if (nextTime <= audio.currentTime) {
      roomTone = 0;
      speechEnvelope = 0;
    }
    for (let i = 0; i < samples.length; i++) {
      const speech = samples[i] / INT16_SCALE;
      // Filtered room tone follows speech and shares its buffer, so barge-in cuts both together.
      roomTone += 0.12 * (Math.random() * 2 - 1 - roomTone);
      const target = Math.min(1, Math.abs(speech) * 12);
      speechEnvelope += (target - speechEnvelope) * (target > speechEnvelope ? 0.012 : 0.0006);
      const mixed = speech + roomTone * speechEnvelope * ROOM_TONE_LEVEL;
      channel[i] = Math.max(-1, Math.min(1, mixed));
    }
    const source = audio.createBufferSource();
    source.buffer = buffer;
    source.connect(audio.destination);
    nextTime = Math.max(audio.currentTime, nextTime);
    source.start(nextTime);
    nextTime += buffer.duration;
    track(source);
  }

  // Stops everything scheduled, so a barge-in is heard immediately.
  function flush() {
    stopThinking();
    const stopping = Array.from(active);
    nextTime = 0;
    for (const source of stopping) {
      const finished = source.onended;
      source.onended = null;
      try { source.stop(); } catch (_) { /* never started */ }
      active.delete(source);
      // Resolves a pending playWav, so nothing awaiting this audio hangs after a flush.
      if (finished) finished();
    }
    if (stopping.length) notify();
  }

  async function playWav(arrayBuffer) {
    if (!(arrayBuffer instanceof ArrayBuffer)) throw new Error("playWav needs an ArrayBuffer");
    stopThinking();
    const audio = context();
    const decoded = await audio.decodeAudioData(arrayBuffer);
    await new Promise((resolve) => {
      const source = audio.createBufferSource();
      source.buffer = decoded;
      source.connect(audio.destination);
      track(source);
      const previous = source.onended;
      source.onended = () => { previous(); resolve(); };
      source.start();
    });
  }

  // Browsers allow audio only after a user gesture, so Start calls this from its click handler.
  function unlock() {
    const audio = context();
    if (audio.state === "suspended") audio.resume();
  }

  function tapKey() {
    const audio = context();
    if (audio.state === "running") {
      const buffer = audio.createBuffer(1, Math.round(0.038 * PCM_RATE), PCM_RATE);
      const samples = buffer.getChannelData(0);
      const pitch = 440 + Math.random() * 180;
      let noise = 0;
      for (let i = 0; i < samples.length; i++) {
        const time = i / PCM_RATE;
        noise += 0.45 * (Math.random() * 2 - 1 - noise);
        const envelope = Math.min(1, time / 0.002) * Math.exp(-time * 145);
        samples[i] = (noise + 0.4 * Math.sin(2 * Math.PI * pitch * time)) * envelope * KEY_TAP_LEVEL;
      }
      const source = audio.createBufferSource();
      source.buffer = buffer;
      source.connect(audio.destination);
      source.onended = () => { if (keyTap === source) keyTap = null; };
      keyTap = source;
      source.start();
    }
    thinkingTimer = setTimeout(tapKey, Math.random() < 0.22 ? 450 : 95 + Math.random() * 95);
  }

  function startThinking() {
    if (thinkingTimer === null) thinkingTimer = setTimeout(tapKey, THINKING_DELAY_MS);
  }

  function stopThinking() {
    clearTimeout(thinkingTimer);
    thinkingTimer = null;
    if (keyTap) {
      keyTap.stop();
      keyTap = null;
    }
  }

  const player = { enqueuePcm, flush, playWav, unlock, startThinking, stopThinking, onPlayingChange: null, PCM_RATE };
  window.NomadPlayer = player;
})();
