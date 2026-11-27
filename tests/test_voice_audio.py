"""Gemini audio adapters, the speech endpoint, and the cascade transcription socket."""

import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from nomad_mcp.voice.audio import GeminiTtsAdapter, TranscriptionRelay, TtsError, wav_to_pcm
from nomad_mcp.voice.prompts import CHECK_PREFIX
from nomad_mcp.voice.routes import PATH_LISTEN, PATH_SESSION, PATH_SPEECH, PATH_TURN
from nomad_mcp.receipts import ReceiptLine
from voice_harness import (
    FakeGeminiClient,
    FakeSession,
    build_api,
    go_away,
    heard,
    interim,
    make_wav,
    read_frames,
    wait_until,
)

PCM = b"\x01\x00\x02\x00\x03\x00"
RECEIPT_SAY = "The flight is six thousand two hundred rupees."


def start(api):
    response = api.client.post(PATH_SESSION, json={})
    assert response.status_code == 200
    return response.json()


def creds(created):
    return {"session_id": created["session_id"], "voice_key": created["voice_key"]}


# ---- adapters ----


def test_wav_to_pcm_strips_the_header():
    assert wav_to_pcm(make_wav(PCM)) == PCM


@pytest.mark.parametrize("bad", [b"", b"not a wav at all"])
def test_wav_to_pcm_rejects_what_is_not_a_wav(bad):
    with pytest.raises(TtsError):
        wav_to_pcm(bad)


async def test_tts_adapter_asks_for_the_configured_model_and_voice():
    client = FakeGeminiClient(tts_pcm=PCM)

    wav = await GeminiTtsAdapter(client, "tts-model", "Kore").synthesize("Hello there")

    assert wav_to_pcm(wav) == PCM
    [call] = client.tts_calls
    assert call["model"] == "tts-model" and call["contents"] == "Hello there"
    assert call["config"].speech_config.voice_config.prebuilt_voice_config.voice_name == "Kore"
    assert list(call["config"].response_modalities) == ["AUDIO"]


async def test_tts_adapter_wraps_any_google_failure():
    adapter = GeminiTtsAdapter(FakeGeminiClient(tts_error=RuntimeError("quota")), "m", "v")

    with pytest.raises(TtsError, match="quota"):
        await adapter.synthesize("Hello")


@pytest.mark.parametrize("text", ["", "   ", None])
async def test_tts_adapter_refuses_empty_text(text):
    with pytest.raises(ValueError):
        await GeminiTtsAdapter(FakeGeminiClient(), "m", "v").synthesize(text)


# ---- voice_modes ----


def test_without_a_gemini_key_only_the_browser_mode_is_offered(sessions, receipt_store, ledger):
    api = build_api(sessions, receipt_store, ledger)

    assert start(api)["voice_modes"] == ["browser"]


def test_with_a_gemini_key_cascade_and_live_follow_the_browser_mode(sessions, receipt_store, ledger):
    api = build_api(sessions, receipt_store, ledger, gemini=FakeGeminiClient())

    assert start(api)["voice_modes"] == ["browser", "cascade", "live"]


# ---- /api/voice/speech ----


@pytest.fixture
def gemini():
    return FakeGeminiClient(tts_pcm=PCM)


@pytest.fixture
def api(sessions, receipt_store, ledger, gemini):
    return build_api(sessions, receipt_store, ledger, gemini=gemini)


def test_speech_has_nothing_to_say_before_the_first_turn(api, gemini):
    created = start(api)

    response = api.client.post(PATH_SPEECH, json=creds(created))

    assert response.status_code == 404 and "error" in response.json()
    assert gemini.tts_calls == []


def test_speech_voices_the_last_approved_reply_as_wav(api, gemini):
    created = start(api)
    assert api.client.post(PATH_TURN, json={**creds(created), "transcript": "hello"}).json()["say"] == "Okay."

    response = api.client.post(PATH_SPEECH, json=creds(created))

    assert response.status_code == 200
    assert response.headers["content-type"] == "audio/wav"
    assert response.headers["cache-control"] == "no-store"
    assert wav_to_pcm(response.content) == PCM
    assert gemini.tts_calls[-1]["contents"] == "Okay."


def test_speech_never_voices_text_from_the_client(api, gemini):
    created = start(api)
    api.client.post(PATH_TURN, json={**creds(created), "transcript": "hello"})

    api.client.post(PATH_SPEECH, json={**creds(created), "text": "Your flight is rupees 1", "say": "evil"})

    assert [call["contents"] for call in gemini.tts_calls] == ["Okay."]


def test_speech_voices_the_correction_not_the_blocked_reply(api, gemini, receipt_store, ledger):
    created = start(api)
    session_id = created["session_id"]
    ledger.fund(session_id, 5_000_000)
    receipt_store.issue(
        session_id, "quote", [ReceiptLine("Flight", 620_000)], ledger.balances(session_id), RECEIPT_SAY, "The flight is ₹6,200."
    )
    since = api.shell.record_heard(session_id, "how much is the flight")

    api.shell.guard_spoken(session_id, "The flight is ₹7,200.", since=since)
    api.client.post(PATH_SPEECH, json=creds(created))

    assert gemini.tts_calls[-1]["contents"] == CHECK_PREFIX + RECEIPT_SAY


def test_speech_reports_tts_failure_as_503_so_the_browser_can_fall_back(sessions, receipt_store, ledger):
    api = build_api(sessions, receipt_store, ledger, gemini=FakeGeminiClient(tts_error=RuntimeError("down")))
    created = start(api)
    api.client.post(PATH_TURN, json={**creds(created), "transcript": "hello"})

    response = api.client.post(PATH_SPEECH, json=creds(created))

    assert response.status_code == 503 and "error" in response.json()


def test_speech_is_unavailable_without_a_gemini_key(sessions, receipt_store, ledger):
    api = build_api(sessions, receipt_store, ledger)
    created = start(api)
    api.client.post(PATH_TURN, json={**creds(created), "transcript": "hello"})

    assert api.client.post(PATH_SPEECH, json=creds(created)).status_code == 503


def test_speech_rejects_the_wrong_voice_key(api):
    created = start(api)

    response = api.client.post(PATH_SPEECH, json={"session_id": created["session_id"], "voice_key": "wrong"})

    assert response.status_code == 403


def test_speech_rejects_bad_json(api):
    assert api.client.post(PATH_SPEECH, content=b"{nope").status_code == 400


def test_speech_reports_a_session_from_before_a_restart_as_gone(api, sessions):
    other = sessions.create_session()

    response = api.client.post(PATH_SPEECH, json={"session_id": other.session_id, "voice_key": other.voice_key})

    assert response.status_code == 410


# ---- /api/voice/listen ----


def close_code(websocket):
    message = websocket.receive()
    assert message["type"] == "websocket.close"
    return message["code"]


def test_listen_closes_4403_for_the_wrong_voice_key(api):
    created = start(api)
    with api.client.websocket_connect(PATH_LISTEN) as websocket:
        websocket.send_json({"session_id": created["session_id"], "voice_key": "wrong"})

        assert close_code(websocket) == 4403


def test_listen_closes_4410_for_a_session_the_server_lost(api, sessions):
    other = sessions.create_session()
    with api.client.websocket_connect(PATH_LISTEN) as websocket:
        websocket.send_json({"session_id": other.session_id, "voice_key": other.voice_key})

        assert close_code(websocket) == 4410


@pytest.mark.parametrize("frame", [b"\x00\x01", "not json", "[1, 2]"])
def test_listen_closes_4400_for_a_bad_first_frame(api, frame):
    with api.client.websocket_connect(PATH_LISTEN) as websocket:
        if isinstance(frame, bytes):
            websocket.send_bytes(frame)
        else:
            websocket.send_text(frame)

        assert close_code(websocket) == 4400


def test_listen_closes_4503_without_a_gemini_key(sessions, receipt_store, ledger):
    api = build_api(sessions, receipt_store, ledger)
    with api.client.websocket_connect(PATH_LISTEN) as websocket:
        assert close_code(websocket) == 4503


def is_type(kind):
    return lambda frame: frame.get("type") == kind


def test_listen_relays_audio_up_and_transcripts_down(sessions, receipt_store, ledger):
    gemini_session = FakeSession([interim("book the"), heard("book the flight")])
    gemini = FakeGeminiClient([gemini_session])
    api = build_api(sessions, receipt_store, ledger, gemini=gemini)
    created = start(api)

    with api.client.websocket_connect(PATH_LISTEN) as websocket:
        websocket.send_json(creds(created))
        frames = read_frames(websocket, is_type("final"))
        websocket.send_bytes(b"\x01\x02\x03\x04")
        wait_until(lambda: gemini_session.sent_of("realtime"), "the audio to reach Gemini")
        websocket.send_json({"type": "pause"})
        wait_until(lambda: len(gemini_session.sent_of("realtime")) == 2, "the pause to reach Gemini")

    assert frames == [
        {"type": "ready"},
        {"type": "interim", "text": "book the"},
        {"type": "final", "text": "book the flight"},
    ]
    [audio_call, pause_call] = gemini_session.sent_of("realtime")
    assert audio_call["audio"].data == b"\x01\x02\x03\x04"
    assert audio_call["audio"].mime_type == "audio/pcm;rate=16000"
    assert pause_call == {"audio_stream_end": True}
    model, config = gemini.connections[0]
    assert model == "transcribe-model"
    assert list(config.response_modalities) == ["TEXT"]
    assert config.input_audio_transcription.mode == "VERBATIM"


def test_listen_closes_the_gemini_connection_when_the_browser_leaves(sessions, receipt_store, ledger):
    gemini_session = FakeSession([heard("hello")])
    api = build_api(sessions, receipt_store, ledger, gemini=FakeGeminiClient([gemini_session]))
    created = start(api)

    with api.client.websocket_connect(PATH_LISTEN) as websocket:
        websocket.send_json(creds(created))
        read_frames(websocket, is_type("final"))
        assert gemini_session.closed is False

    wait_until(lambda: gemini_session.closed, "the Gemini connection to close")


def test_listen_reconnects_to_gemini_while_the_browser_socket_stays_open(sessions, receipt_store, ledger):
    first = FakeSession([heard("one"), go_away()])
    second = FakeSession([heard("two")])
    gemini = FakeGeminiClient([first, second])
    api = build_api(sessions, receipt_store, ledger, gemini=gemini)
    created = start(api)

    with api.client.websocket_connect(PATH_LISTEN) as websocket:
        websocket.send_json(creds(created))
        frames = read_frames(websocket, lambda frame: frame.get("text") == "two")

    assert [frame.get("text") for frame in frames[1:]] == ["one", "two"]
    assert len(gemini.connections) == 2 and first.closed


def test_listen_tells_the_browser_when_gemini_keeps_failing(sessions, receipt_store, ledger):
    api = build_api(sessions, receipt_store, ledger, gemini=FakeGeminiClient([]))
    created = start(api)

    with api.client.websocket_connect(PATH_LISTEN) as websocket:
        websocket.send_json(creds(created))
        frames = read_frames(websocket, is_type("error"))

    assert frames[-1]["message"]


# ---- reconnect health ----


class _DyingConnection:
    async def send_audio(self, pcm):
        pass

    async def end_audio(self):
        pass

    async def transcripts(self):
        raise ConnectionError("closed by Gemini")  # what the SDK raises when the socket drops without go_away
        yield


class _DyingAdapter:
    def __init__(self):
        self.connects = 0

    @asynccontextmanager
    async def connect(self):
        self.connects += 1
        yield _DyingConnection()


class _Browser:
    def __init__(self):
        self.sent = []
        self.leave = asyncio.Event()

    async def receive(self):
        await self.leave.wait()
        return {"type": "websocket.disconnect"}

    async def send_text(self, text):
        self.sent.append(json.loads(text))


async def _run_relay(healthy_after_s):
    adapter, browser = _DyingAdapter(), _Browser()
    relay = TranscriptionRelay(adapter, reconnect_delay_s=0, max_failures=2, healthy_after_s=healthy_after_s)
    task = asyncio.create_task(relay.run(browser, "s1"))
    await asyncio.sleep(0.2)
    browser.leave.set()
    await asyncio.wait_for(task, 2)
    return adapter, browser


async def test_connections_that_lived_long_enough_are_rotation_not_failure():
    adapter, browser = await _run_relay(healthy_after_s=0)

    assert adapter.connects > 2 and browser.sent == []


async def test_connections_that_die_at_once_are_given_up_on():
    adapter, browser = await _run_relay(healthy_after_s=60)

    assert adapter.connects == 2 and browser.sent[-1]["type"] == "error"


async def test_closing_a_socket_the_browser_already_dropped_is_quiet():
    # Starlette raises WebSocketDisconnect, not RuntimeError, when the peer is already gone.
    from starlette.websockets import WebSocketDisconnect

    from nomad_mcp.voice.routes import _close_quietly

    class GoneSocket:
        async def close(self, code):
            raise WebSocketDisconnect(code=1006)

    await _close_quietly(GoneSocket(), 1000)
