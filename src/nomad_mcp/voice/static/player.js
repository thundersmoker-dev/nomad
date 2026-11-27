"use strict";
// Audio playback: raw PCM16 mono 24 kHz chunks scheduled back to back (live), and whole WAV replies (cascade).
(function () {
  const PCM_RATE = 24000;
  const INT16_SCALE = 32768;
  const ROOM_TONE_LEVEL = 0.003; // peak level before filtering and the speech envelope
  let ctx = null;
  let nextTime = 0;
  let roomTone = 0;
  let speechEnvelope = 0;
  const active = new Set();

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

  const player = { enqueuePcm, flush, playWav, unlock, onPlayingChange: null, PCM_RATE };
  window.NomadPlayer = player;
})();
