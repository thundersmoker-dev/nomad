"use strict";
// Microphone capture: getUserMedia -> AudioWorklet -> PCM16 mono 16 kHz frames of ~100 ms.
(function () {
  const TARGET_RATE = 16000;
  const FRAME_SAMPLES = 1600;
  const WORKLET_NAME = "nomad-capture";
  const INT16_MAX = 32767;
  const WORKLET_SOURCE = `
    class Capture extends AudioWorkletProcessor {
      process(inputs) {
        const channel = inputs[0] && inputs[0][0];
        if (channel) this.port.postMessage(channel.slice());
        return true;
      }
    }
    registerProcessor("${WORKLET_NAME}", Capture);`;

  // Averaging each output sample's input window works for any input rate (48000, 44100, ...) and
  // doubles as a cheap low-pass filter; the carry keeps chunk boundaries seamless.
  function createDownsampler(inRate, outRate) {
    if (!(inRate > 0) || !(outRate > 0)) throw new Error("sample rates must be positive");
    const ratio = inRate / outRate;
    let carry = new Float32Array(0);
    let pos = 0;
    return function push(input) {
      const buf = new Float32Array(carry.length + input.length);
      buf.set(carry);
      buf.set(input, carry.length);
      const out = [];
      while (pos + ratio <= buf.length + 1e-9) {
        const start = Math.floor(pos);
        const end = Math.min(Math.max(Math.ceil(pos + ratio - 1e-9), start + 1), buf.length);
        let sum = 0;
        for (let i = start; i < end; i++) sum += buf[i];
        out.push(sum / (end - start));
        pos += ratio;
      }
      const consumed = Math.min(Math.floor(pos), buf.length);
      carry = buf.slice(consumed);
      pos -= consumed;
      return out;
    };
  }

  function toInt16(sample) {
    const clamped = Math.max(-1, Math.min(1, sample));
    return Math.round(clamped * INT16_MAX);
  }

  // Emits fixed-size little-endian PCM16 frames as ArrayBuffers.
  function createFramer(inRate, onFrame) {
    if (typeof onFrame !== "function") throw new Error("onFrame must be a function");
    const downsample = createDownsampler(inRate, TARGET_RATE);
    let frame = new Int16Array(FRAME_SAMPLES);
    let filled = 0;
    return function push(floats) {
      for (const sample of downsample(floats)) {
        frame[filled++] = toInt16(sample);
        if (filled === FRAME_SAMPLES) {
          onFrame(frame.buffer);
          frame = new Int16Array(FRAME_SAMPLES);
          filled = 0;
        }
      }
    };
  }

  async function start(onFrame) {
    if (typeof onFrame !== "function") throw new Error("onFrame must be a function");
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
    let ctx = null;
    try {
      ctx = new AudioContext();
      const url = URL.createObjectURL(new Blob([WORKLET_SOURCE], { type: "text/javascript" }));
      try { await ctx.audioWorklet.addModule(url); } finally { URL.revokeObjectURL(url); }
      const source = ctx.createMediaStreamSource(stream);
      const node = new AudioWorkletNode(ctx, WORKLET_NAME);
      const mute = ctx.createGain();
      // Browsers only pull a worklet that reaches the destination; muted so the mic is not played back.
      mute.gain.value = 0;
      const push = createFramer(ctx.sampleRate, onFrame);
      node.port.onmessage = (event) => push(event.data);
      source.connect(node);
      node.connect(mute);
      mute.connect(ctx.destination);
      return {
        stop() {
          node.port.onmessage = null;
          source.disconnect();
          node.disconnect();
          stream.getTracks().forEach((track) => track.stop());
          ctx.close();
        },
      };
    } catch (err) {
      stream.getTracks().forEach((track) => track.stop());
      if (ctx) ctx.close();
      throw err;
    }
  }

  window.NomadMic = { start, createDownsampler, createFramer, TARGET_RATE, FRAME_SAMPLES };
})();
