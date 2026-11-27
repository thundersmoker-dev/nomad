"""Gemini audio adapters for the voice modes: text to speech, and speech to text over the Live API.

Everything Google-specific sits behind two small classes so the routes and the live bridge can be
tested with fakes. Both take an already-built client; nothing here reads the environment.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import time
import wave
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from google import genai
from google.genai import types as genai_types

logger = logging.getLogger(__name__)

# The free key serves TTS and the Live models only on v1beta; the text agent keeps the default.
GEMINI_API_VERSION = "v1beta"
MIC_AUDIO_MIME = "audio/pcm;rate=16000"
TTS_SAMPLE_RATE_HZ = 24000
VERBATIM = "VERBATIM"

KEY_TYPE = "type"
KEY_TEXT = "text"
TYPE_PAUSE = "pause"
TYPE_INTERIM = "interim"
TYPE_FINAL = "final"
TYPE_ERROR = "error"

RECONNECT_DELAY_S = 0.3
HEALTHY_CONNECTION_S = 5.0  # a connection open this long was working, whatever ended it
MAX_RECONNECT_FAILURES = 3  # in a row, without a single transcript in between


def build_gemini_client(api_key: str) -> genai.Client:
    if not api_key:
        raise ValueError("api_key is required")
    return genai.Client(api_key=api_key, http_options={"api_version": GEMINI_API_VERSION})


class TtsError(RuntimeError):
    """Gemini could not turn the text into speech; the browser falls back to its own voice."""


class GeminiTtsAdapter:
    def __init__(self, client: Any, model: str, voice: str) -> None:
        if client is None or not model or not voice:
            raise ValueError("client, model and voice are required")
        self._client = client
        self._model = model
        self._voice = voice

    async def synthesize(self, text: str) -> bytes:
        """A WAV (24 kHz mono 16-bit) of `text`. Raises TtsError on any failure."""
        if not isinstance(text, str) or not text.strip():
            raise ValueError("text must be a non-empty string")
        config = genai_types.GenerateContentConfig(
            response_modalities=["AUDIO"],
            speech_config=genai_types.SpeechConfig(
                voice_config=genai_types.VoiceConfig(
                    prebuilt_voice_config=genai_types.PrebuiltVoiceConfig(voice_name=self._voice)
                )
            ),
        )
        try:
            response = await self._client.aio.models.generate_content(model=self._model, contents=text, config=config)
            audio = response.candidates[0].content.parts[0].inline_data.data
        except Exception as error:
            raise TtsError(f"speech synthesis failed: {type(error).__name__}: {error}") from error
        if not audio:
            raise TtsError("speech synthesis returned no audio")
        return audio


def wav_to_pcm(wav_bytes: bytes) -> bytes:
    """The raw PCM16 samples of a WAV: the live player takes frames without a header."""
    try:
        with wave.open(io.BytesIO(wav_bytes)) as reader:
            return reader.readframes(reader.getnframes())
    except (wave.Error, EOFError) as error:
        raise TtsError(f"not a readable WAV: {error}") from error


# ---------------------------------------------------------------------------------------------
# Speech to text (cascade mode)
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Transcript:
    text: str
    final: bool


class TranscribeConnection:
    """One open Live connection to the transcribe model. Audio in, transcripts out; never text in."""

    def __init__(self, session: Any) -> None:
        self._session = session

    async def send_audio(self, pcm: bytes) -> None:
        await self._session.send_realtime_input(audio=genai_types.Blob(data=pcm, mime_type=MIC_AUDIO_MIME))

    async def end_audio(self) -> None:
        await self._session.send_realtime_input(audio_stream_end=True)

    async def transcripts(self) -> AsyncIterator[Transcript]:
        """Until the server says go_away; a closed connection raises out of the SDK instead."""
        while True:  # receive() returns after each turn_complete; the connection itself lives on
            async for message in self._session.receive():
                if getattr(message, "go_away", None) is not None:
                    return
                content = getattr(message, "server_content", None)
                for attribute, final in (("interim_input_transcription", False), ("input_transcription", True)):
                    text = getattr(getattr(content, attribute, None), "text", None)
                    if text:
                        yield Transcript(text, final)


class GeminiTranscribeAdapter:
    def __init__(self, client: Any, model: str) -> None:
        if client is None or not model:
            raise ValueError("client and model are required")
        self._client = client
        self._model = model

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[TranscribeConnection]:
        config = genai_types.LiveConnectConfig(
            response_modalities=[genai_types.Modality.TEXT],
            input_audio_transcription=genai_types.AudioTranscriptionConfig(language_codes=[], mode=VERBATIM),
        )
        async with self._client.aio.live.connect(model=self._model, config=config) as session:
            yield TranscribeConnection(session)


PAUSE = object()
BROWSER_GONE = object()


class TranscriptionRelay:
    """Carries the browser's microphone to Gemini and the transcripts back, across Gemini reconnects.

    Why it reconnects: a Live connection lasts about ten minutes, and the traveller should not have
    to notice. The browser socket stays open the whole time.
    """

    def __init__(
        self,
        adapter: GeminiTranscribeAdapter,
        *,
        reconnect_delay_s: float = RECONNECT_DELAY_S,
        max_failures: int = MAX_RECONNECT_FAILURES,
        healthy_after_s: float = HEALTHY_CONNECTION_S,
    ) -> None:
        if adapter is None:
            raise ValueError("adapter is required")
        self._adapter = adapter
        self._reconnect_delay_s = reconnect_delay_s
        self._max_failures = max_failures
        self._healthy_after_s = healthy_after_s

    async def run(self, browser: Any, session_id: str) -> None:
        """Relay until the browser disconnects or Gemini keeps failing. Leaves no task or connection behind."""
        audio: asyncio.Queue = asyncio.Queue()
        reader = asyncio.create_task(read_browser(browser, audio))
        try:
            await self._relay(browser, audio, reader, session_id)
        finally:
            await stop_task(reader)

    async def _relay(self, browser: Any, audio: asyncio.Queue, reader: asyncio.Task, session_id: str) -> None:
        failures = 0
        while not reader.done():
            progressed = await self._one_connection(browser, audio, session_id)
            if reader.done():
                return
            failures = 0 if progressed else failures + 1
            if failures >= self._max_failures:
                logger.error("transcription for session %s keeps failing; giving up", session_id)
                await send_json(browser, {KEY_TYPE: TYPE_ERROR, "message": "The speech service is not responding."})
                return
            await asyncio.sleep(self._reconnect_delay_s)

    async def _one_connection(self, browser: Any, audio: asyncio.Queue, session_id: str) -> bool:
        """True if the connection was healthy: it delivered a transcript or stayed open long enough.

        Why time counts: a quiet traveller yields no transcript, and Gemini ends long connections
        itself, sometimes by closing the socket; neither is a failure.
        """
        opened = time.monotonic()
        try:
            async with self._adapter.connect() as connection:
                sender = asyncio.create_task(_forward_audio(audio, connection))
                receiver = asyncio.create_task(_forward_transcripts(connection, browser))
                try:
                    await asyncio.wait({sender, receiver}, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    await stop_task(sender)
                    await stop_task(receiver)
                lived = time.monotonic() - opened
                return _progressed(receiver, session_id) or _progressed(sender, session_id) or lived >= self._healthy_after_s
        except Exception:
            logger.exception("transcription connection for session %s failed", session_id)
            return False


def _progressed(task: asyncio.Task, session_id: str) -> bool:
    if task.cancelled():
        return False
    error = task.exception()
    if error is not None:
        logger.error("transcription task for session %s ended with %r", session_id, error)
        return False
    return task.result() is True


async def stop_task(task: asyncio.Task) -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def read_browser(browser: Any, audio: asyncio.Queue) -> None:
    try:
        while True:
            message = await browser.receive()
            if message["type"] == "websocket.disconnect":
                return
            if message.get("bytes") is not None:
                audio.put_nowait(message["bytes"])
            elif _is_pause(message.get("text")):
                audio.put_nowait(PAUSE)
    finally:
        audio.put_nowait(BROWSER_GONE)  # wakes the sender so the relay can stop


def _is_pause(text: str | None) -> bool:
    try:
        frame = json.loads(text or "")
    except ValueError:
        return False
    return isinstance(frame, dict) and frame.get(KEY_TYPE) == TYPE_PAUSE


async def _forward_audio(audio: asyncio.Queue, connection: TranscribeConnection) -> bool:
    while True:
        item = await audio.get()
        if item is BROWSER_GONE:
            return False
        if item is PAUSE:
            await connection.end_audio()
        else:
            await connection.send_audio(item)


async def _forward_transcripts(connection: TranscribeConnection, browser: Any) -> bool:
    progressed = False
    async for transcript in connection.transcripts():
        progressed = True
        kind = TYPE_FINAL if transcript.final else TYPE_INTERIM
        await send_json(browser, {KEY_TYPE: kind, KEY_TEXT: transcript.text})
    return progressed


async def send_json(browser: Any, payload: dict[str, Any]) -> None:
    await browser.send_text(json.dumps(payload))
