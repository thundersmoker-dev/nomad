"""Fakes for the Gemini voice modes: a Google client whose Live sessions are scripted, a toolbox, and routes."""

import asyncio
import io
import json
import time
import wave
from contextlib import asynccontextmanager
from types import SimpleNamespace

from starlette.applications import Starlette
from starlette.testclient import TestClient

from nomad_mcp.voice.agent import ToolOutcome, ToolSpec
from nomad_mcp.voice.routes import register_voice_routes

ITINERARY = [{"title": "IndiGo 6E 512", "price_paise": 620_000}]
POLL_S = 0.005
SETTLE_LIMIT_S = 5.0
WAIT_LIMIT_S = 5.0


def make_wav(pcm: bytes, rate: int = 24000) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(rate)
        writer.writeframes(pcm)
    return buffer.getvalue()


# ---- Live messages, shaped like google-genai's LiveServerMessage but only as far as the code reads them ----


def content_message(**fields):
    return SimpleNamespace(server_content=SimpleNamespace(**fields), tool_call=None, go_away=None)


def heard(text):
    return content_message(input_transcription=SimpleNamespace(text=text))


def interim(text):
    return content_message(interim_input_transcription=SimpleNamespace(text=text))


def said(text):
    return content_message(output_transcription=SimpleNamespace(text=text))


def audio(data):
    return content_message(model_turn=SimpleNamespace(parts=[SimpleNamespace(inline_data=SimpleNamespace(data=data))]))


def turn_complete():
    return content_message(turn_complete=True)


def interrupted():
    return content_message(interrupted=True)


def go_away():
    return SimpleNamespace(server_content=None, tool_call=None, go_away=SimpleNamespace(time_left="1s"))


def resumption_handle(handle):
    return SimpleNamespace(
        server_content=None,
        tool_call=None,
        go_away=None,
        session_resumption_update=SimpleNamespace(new_handle=handle, resumable=True),
    )


def tool_call(call_id, name, args=None):
    call = SimpleNamespace(id=call_id, name=name, args=args or {})
    return SimpleNamespace(server_content=None, tool_call=SimpleNamespace(function_calls=[call]), go_away=None)


class WaitFor:
    """A script step that holds the stream until the code under test has done something."""

    def __init__(self, predicate):
        self.predicate = predicate


def pause(seconds):
    """Hold the stream for a while, so a task started by the previous message gets to run first."""
    started = []

    def elapsed(session):
        started.append(started[0] if started else time.monotonic())
        return time.monotonic() - started[0] >= seconds

    return WaitFor(elapsed)


def after_tool_response():
    return WaitFor(lambda session: session.sent_of("tool_response"))


class FakeSession:
    """Plays its script from receive(), then stays open until the bridge closes it, like a real connection."""

    def __init__(self, script=()):
        self.script = list(script)
        self.sent: list[tuple[str, dict]] = []
        self.closed = False
        self._position = 0

    def sent_of(self, kind):
        return [fields for name, fields in self.sent if name == kind]

    async def send_realtime_input(self, **fields):
        self.sent.append(("realtime", fields))

    async def send_tool_response(self, **fields):
        self.sent.append(("tool_response", fields))

    async def send_client_content(self, **fields):
        self.sent.append(("client_content", fields))

    async def receive(self):
        while self._position < len(self.script):
            item = self.script[self._position]
            self._position += 1
            if isinstance(item, WaitFor):
                while not item.predicate(self):
                    await asyncio.sleep(POLL_S)
            elif isinstance(item, Exception):
                raise item
            else:
                yield item
        await asyncio.Event().wait()


class FakeGeminiClient:
    """`aio.live.connect` hands out the given sessions in order; `aio.models.generate_content` is the TTS."""

    def __init__(self, sessions=(), tts_pcm=b"\x01\x00" * 8, tts_error=None):
        self.sessions = list(sessions)
        self.opened = []
        self.connections: list[tuple[str, object]] = []
        self.tts_calls: list[dict] = []
        self.tts_pcm = tts_pcm
        self.tts_error = tts_error
        self.aio = SimpleNamespace(live=SimpleNamespace(connect=self._connect), models=SimpleNamespace(generate_content=self._tts))

    @asynccontextmanager
    async def _connect(self, *, model, config):
        self.connections.append((model, config))
        if not self.sessions:
            raise ConnectionError("no more scripted sessions")
        session = self.sessions.pop(0)
        if isinstance(session, BaseException):
            raise session
        self.opened.append(session)
        try:
            yield session
        finally:
            session.closed = True

    async def _tts(self, *, model, contents, config):
        self.tts_calls.append({"model": model, "contents": contents, "config": config})
        if self.tts_error is not None:
            raise self.tts_error
        part = SimpleNamespace(inline_data=SimpleNamespace(data=make_wav(self.tts_pcm), mime_type="audio/wav"))
        return SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[part]))])


class FakeToolbox:
    """Tools that record each call together with what the shell had on record when it ran."""

    def __init__(self, events, probe, on_call=None):
        self.events = events
        self.probe = probe  # () -> the traveller utterances recorded so far
        self.on_call = on_call

    async def list_tools(self):
        schema = {"type": "object", "properties": {"city": {"type": "string"}}}
        return [ToolSpec("search_flights", "Find flights", schema), ToolSpec("hold", "Hold a booking", schema)]

    async def call(self, name, arguments):
        self.events.append(("tool", name, arguments, self.probe()))
        if self.on_call is not None:
            self.on_call(name)
        return ToolOutcome(text="{}", is_error=False, data={"say": "ok"})


def toolbox_factory(toolbox):
    @asynccontextmanager
    async def connect(mcp_token):
        yield toolbox

    return connect


def voice_settings(**overrides):
    values = dict(
        port=8000,
        plant_misquote_turn=None,
        gemini_api_key=None,
        gemini_live_model="live-model",
        gemini_transcribe_model="transcribe-model",
        gemini_tts_model="tts-model",
        gemini_tts_voice="Kore",
    )
    return SimpleNamespace(**{**values, **overrides})


def build_api(sessions, receipt_store, ledger, *, gemini=None, toolbox=None):
    """Voice routes over the real stores. With `gemini` (a FakeGeminiClient) the key is set and Gemini modes exist."""

    class NoAgent:
        async def respond(self, session, transcript):
            return "Okay."

    routes: list = []
    service = SimpleNamespace(
        sessions=sessions, receipts=receipt_store, ledger=ledger, itinerary_snapshot=lambda session_id: ITINERARY
    )
    settings = voice_settings(gemini_api_key="test-key" if gemini else None)
    shell = register_voice_routes(
        routes,
        service,
        settings,
        agent=NoAgent(),
        toolbox_factory=toolbox_factory(toolbox) if toolbox else None,
        gemini_client_factory=lambda api_key: gemini,
    )
    return SimpleNamespace(client=TestClient(Starlette(routes=routes)), shell=shell, ledger=ledger, receipts=receipt_store)


def wait_until(condition, message="condition"):
    """Poll from the test thread: the server side runs on another thread."""
    waited = 0.0
    while not condition():
        if waited > WAIT_LIMIT_S:
            raise AssertionError(f"timed out waiting for {message}")
        time.sleep(POLL_S)
        waited += POLL_S


def read_frames(websocket, until):
    """JSON and binary frames from the server up to and including the first JSON frame `until(frame)` accepts."""
    frames = []
    while True:
        message = websocket.receive()
        if message["type"] == "websocket.close":
            raise AssertionError(f"socket closed ({message.get('code')}) before the expected frame; got {frames}")
        frame = message["bytes"] if message.get("bytes") is not None else json.loads(message["text"])
        frames.append(frame)
        if isinstance(frame, dict) and until(frame):
            return frames


def settle(websocket, gemini) -> None:
    """Close from the browser side and give the server a bounded moment to finish.

    The test client cancels an app that is still running when its context exits, and that
    cancellation surfaces in the test as a CancelledError. Under uvicorn the relay simply finishes.
    """
    websocket.close(1000)
    waited = 0.0
    while not all(session.closed for session in gemini.opened) and waited < SETTLE_LIMIT_S:
        time.sleep(POLL_S)
        waited += POLL_S
    time.sleep(POLL_S)  # the endpoint's own close runs just after the Gemini session ends
