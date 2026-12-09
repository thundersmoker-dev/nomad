"""Live mode: the bridge between the browser, a Gemini native-audio session, the MCP tools and the checker."""

import asyncio
from contextlib import contextmanager

import pytest
from google.genai import types as genai_types

from nomad_mcp.receipts import ReceiptLine
from nomad_mcp.voice.agent import ToolOutcome
from nomad_mcp.voice.prompts import CHECK_PREFIX, LIVE_SYSTEM_PROMPT
from nomad_mcp.voice.routes import PATH_LIVE, PATH_SESSION
from nomad_mcp.voice.shell import VoiceShell
from voice_harness import (
    FakeGeminiClient,
    FakeSession,
    FakeToolbox,
    after_tool_response,
    audio,
    build_api,
    content_message,
    go_away,
    heard,
    interrupted,
    pause,
    read_frames,
    resumption_handle,
    said,
    settle,
    tool_call,
    turn_complete,
    wait_until,
)

FLIGHT_PAISE = 620_000
RECEIPT_SAY = "The flight is six thousand two hundred rupees."
RECEIPT_DISPLAY = "The flight is ₹6,200."
MODEL_PCM = b"\x09\x00" * 4
CORRECTION_PCM = b"\x07\x00" * 4


def is_type(kind):
    return lambda frame: isinstance(frame, dict) and frame.get("type") == kind


class Live:
    """One live conversation wired to fakes. `events` records every tool call with the utterances on file at that moment."""

    def __init__(self, sessions, receipt_store, ledger, script, *, extra_sessions=(), tts_error=None, issue_receipt=True):
        self.sessions = sessions
        self.session = FakeSession(script)
        self.gemini = FakeGeminiClient([self.session, *extra_sessions], tts_pcm=CORRECTION_PCM, tts_error=tts_error)
        self.events: list = []
        self.created = None

        def issue(_name):
            if issue_receipt:
                receipt_store.issue(
                    self.created["session_id"],
                    "quote",
                    [ReceiptLine("IndiGo 6E 512", FLIGHT_PAISE)],
                    ledger.balances(self.created["session_id"]),
                    RECEIPT_SAY,
                    RECEIPT_DISPLAY,
                )

        self.toolbox = FakeToolbox(self.events, lambda: self.utterance_texts(), on_call=issue)
        self.api = build_api(sessions, receipt_store, ledger, gemini=self.gemini, toolbox=self.toolbox)
        self.created = self.api.client.post(PATH_SESSION, json={}).json()
        ledger.fund(self.created["session_id"], 5_000_000)

    def utterance_texts(self):
        return [u.text for u in self.sessions.utterances(self.created["session_id"])]

    def credentials(self):
        return {"session_id": self.created["session_id"], "voice_key": self.created["voice_key"]}

    @contextmanager
    def connect(self):
        with self.api.client.websocket_connect(PATH_LIVE) as websocket:
            yield websocket
            settle(websocket, self.gemini)


@pytest.fixture
def make_live(sessions, receipt_store, ledger):
    def build(script, **options):
        return Live(sessions, receipt_store, ledger, script, **options)

    return build


def run_conversation(live, until="turn", *, send=()):
    """Open the socket, play the script until a frame of type `until`, and return every frame seen."""
    with live.connect() as websocket:
        websocket.send_json(live.credentials())
        for frame in send:
            websocket.send_bytes(frame)
        return read_frames(websocket, until if callable(until) else is_type(until))


BOOK_TURN = [
    heard("book the seven ten"),
    heard(" flight"),
    tool_call("call-7", "search_flights", {"city": "Goa"}),
    after_tool_response(),
    audio(MODEL_PCM),
    said("The flight is ₹6,200."),
    turn_complete(),
]


# ---- the trust gate ----


def test_a_tool_runs_only_after_the_traveller_words_are_on_record(make_live):
    live = make_live(BOOK_TURN)

    run_conversation(live)

    [(_, name, arguments, utterances_on_file)] = live.events
    assert name == "search_flights" and arguments == {"city": "Goa"}
    assert utterances_on_file == ["book the seven ten flight"]


def test_a_tool_call_that_beats_the_transcript_waits_for_it(make_live):
    live = make_live(
        [tool_call("call-1", "hold"), pause(0.2), heard("yes please"), after_tool_response(), said("Done."), turn_complete()]
    )

    run_conversation(live)

    assert live.events[0][3] == ["yes please"]


def test_a_late_fragment_of_the_same_sentence_is_on_record_before_the_tool_runs(make_live):
    live = make_live(
        [heard("yes"), tool_call("call-1", "hold"), pause(0.1), heard(", actually no"), after_tool_response(), turn_complete()]
    )

    run_conversation(live)

    assert live.events[0][3] == ["yes, actually no"]


def test_a_figure_is_not_backed_by_a_receipt_from_an_earlier_turn(make_live):
    live = make_live([*BOOK_TURN, said("It is ₹6,200."), turn_complete()])

    turns_seen = []

    def second_turn_done(frame):
        turns_seen.extend([frame] if is_type("turn")(frame) else [])
        return len(turns_seen) == 2

    frames = run_conversation(live, until=second_turn_done)

    assert any(event["blocked"] for event in frames[-1]["checker_events"])


def test_a_tool_runs_without_words_once_the_wait_runs_out(make_live):
    live = make_live([tool_call("call-1", "search_flights"), after_tool_response(), said("Hi."), turn_complete()])

    run_conversation(live)  # no transcript ever arrives: waits the full gate time, then runs

    assert live.events[0][3] == [] and live.utterance_texts() == []


def test_each_traveller_turn_is_recorded_exactly_once(make_live):
    live = make_live(
        [*BOOK_TURN, heard("what about hotels"), said("Let me look."), turn_complete()]
    )
    with live.connect() as websocket:
        websocket.send_json(live.credentials())
        frames = read_frames(websocket, is_type("turn"))
        frames += read_frames(websocket, is_type("turn"))

    assert live.utterance_texts() == ["book the seven ten flight", "what about hotels"]
    assert sum(1 for f in frames if is_type("turn")(f)) == 2


def test_a_turn_with_no_tool_call_records_the_words_when_it_completes(make_live):
    live = make_live([heard("hello there"), said("Hi."), turn_complete()])

    run_conversation(live)

    assert live.utterance_texts() == ["hello there"]


def test_an_utterance_the_shell_cannot_record_stops_the_tool_and_tells_the_model(make_live, monkeypatch):
    live = make_live(BOOK_TURN)

    def refuse(self, session_id, text):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(VoiceShell, "record_heard", refuse)
    run_conversation(live)

    assert live.events == []
    [response] = live.session.sent_of("tool_response")[0]["function_responses"]
    assert response.id == "call-7" and "error" in response.response


# ---- tools ----


def test_the_live_config_declares_every_tool_as_blocking(make_live):
    live = make_live([said("Hi."), turn_complete()])

    run_conversation(live)

    model, config = live.gemini.connections[0]
    assert model == "live-model"
    declarations = config["tools"][0]["function_declarations"]
    assert [d["name"] for d in declarations] == ["search_flights", "hold"]
    assert all(d["behavior"] == "BLOCKING" for d in declarations)
    assert config["system_instruction"] == LIVE_SYSTEM_PROMPT
    assert config["response_modalities"] == ["AUDIO"]
    # The real SDK must accept exactly what we send.
    parsed = genai_types.LiveConnectConfig.model_validate(config)
    assert all(d.behavior == genai_types.Behavior.BLOCKING for d in parsed.tools[0].function_declarations)
    assert parsed.speech_config.language_code == "en-IN"
    assert parsed.input_audio_transcription.language_codes == ["en-IN", "hi-IN"]
    assert parsed.realtime_input_config.activity_handling == genai_types.ActivityHandling.START_OF_ACTIVITY_INTERRUPTS
    assert parsed.realtime_input_config.automatic_activity_detection.silence_duration_ms == 1050


def test_filler_only_does_not_play_or_record_a_reply(make_live):
    live = make_live([
        heard("Uhh…"), audio(MODEL_PCM), said("Take your time."), turn_complete(),
        heard("Goa please."), said("What is your budget?"), turn_complete(),
    ])

    frames = run_conversation(live)

    assert MODEL_PCM not in frames
    assert not any(frame.get("text") == "Take your time." for frame in frames if isinstance(frame, dict))
    assert live.utterance_texts() == ["Goa please."]
    assert frames[-1]["display"] == "What is your budget?"


def test_filler_followed_by_words_keeps_the_utterance_and_reply(make_live):
    live = make_live([
        heard("Umm"), audio(b"\x00\x00"), said("Take your time."), heard(" let's go to Goa"),
        audio(MODEL_PCM), said("What is your budget?"), turn_complete(),
    ])

    frames = run_conversation(live)

    assert MODEL_PCM in frames
    assert b"\x00\x00" not in frames
    assert frames[-1]["display"] == "What is your budget?"
    assert live.utterance_texts() == ["Umm let's go to Goa"]


def test_tool_results_go_back_with_the_id_the_model_sent(make_live):
    live = make_live(BOOK_TURN)

    run_conversation(live)

    [response] = live.session.sent_of("tool_response")[0]["function_responses"]
    assert (response.id, response.name) == ("call-7", "search_flights")
    assert response.response == {"say": "ok"}


def test_successful_cancellation_is_reported_even_if_gemini_omits_it(make_live, monkeypatch):
    live = make_live([
        heard("Yes"), tool_call("cancel-1", "apply_change"), after_tool_response(),
        said("Anything else?"), turn_complete(),
    ])
    message = "Done. The hotel is cancelled."

    async def apply(name, arguments):
        return ToolOutcome("", False, {
            "ok": True, "action": "cancel", "say": message, "display": message,
        })

    monkeypatch.setattr(live.toolbox, "call", apply)
    frames = run_conversation(live, until="cancellation_speech")
    assert next(frame for frame in frames if is_type("turn")(frame))["cancellation_display"] == message
    assert frames[-1]["text"] == message


def test_explicit_end_emits_a_mic_stop_event(make_live):
    live = make_live([heard("Okay, end the session."), said("Goodbye."), turn_complete()])
    frames = run_conversation(live, until="end_voice")
    assert "stopped listening" in frames[-1]["text"]


# ---- what the browser sees ----


def test_email_turn_suppresses_improvised_model_audio_and_shows_server_status(make_live, monkeypatch):
    async def status(self, session_id, transcript):
        assert transcript == "Is the email sent?"
        return "Email not sent yet."

    monkeypatch.setattr(VoiceShell, "handles_delivery", lambda self, sid, text: text == "Is the email sent?")
    monkeypatch.setattr(VoiceShell, "delivery_reply", status)
    live = make_live([heard("Is the email sent?"), audio(MODEL_PCM), said("It's on its way."), turn_complete()])
    frames = run_conversation(live, until="delivery")
    assert MODEL_PCM not in frames
    assert not any(is_type("said")(frame) for frame in frames)
    assert frames[-1]["text"] == "Email not sent yet."


def test_the_browser_gets_heard_said_audio_and_the_turn_snapshot(make_live):
    live = make_live(BOOK_TURN)

    frames = run_conversation(live)

    assert frames[0] == {"type": "ready"}
    heards = [f for f in frames if is_type("heard")(f)]
    assert [(f["text"], f["final"]) for f in heards] == [
        ("book the seven ten", False),
        ("book the seven ten flight", False),
        ("book the seven ten flight", True),
    ]
    assert {"type": "said", "text": "The flight is ₹6,200."} in frames
    assert MODEL_PCM in frames
    turn = frames[-1]
    assert set(turn) == {
        "type", "display", "checked_display", "heard", "quotes", "checker_events",
        "balances", "budget", "itinerary", "receipts",
    }
    assert turn["display"] == "The flight is ₹6,200."
    assert [(e["blocked"], e["paise"]) for e in turn["checker_events"]] == [(False, FLIGHT_PAISE)]
    assert len(turn["receipts"]) == 1


def test_an_interruption_is_forwarded_so_the_browser_can_flush_playback(make_live):
    live = make_live([said("The flight"), interrupted(), heard("wait"), turn_complete(), said("Okay."), turn_complete()])

    frames = run_conversation(live, until=lambda frame: is_type("turn")(frame) and frame["display"] == "Okay.")

    assert {"type": "interrupted"} in frames
    assert live.utterance_texts() == ["wait"]


def test_an_interruption_keeps_speech_and_discards_audio_in_the_same_event(make_live):
    combined = content_message(
        interrupted=True,
        turn_complete=True,
        input_transcription=heard("ek minute").server_content.input_transcription,
        model_turn=audio(MODEL_PCM).server_content.model_turn,
    )
    live = make_live([said("The flight"), combined, said("Sure."), turn_complete()])

    frames = run_conversation(live, until=lambda frame: is_type("turn")(frame) and frame["display"] == "Sure.")

    assert MODEL_PCM not in frames
    assert frames.index({"type": "interrupted"}) < frames.index({"type": "heard", "text": "ek minute", "final": False})
    assert live.utterance_texts() == ["ek minute"]


def test_an_interrupted_tool_cannot_use_the_next_utterance(make_live):
    live = make_live([
        tool_call("call-7", "hold", {}),
        interrupted(),
        heard("yes"),
        turn_complete(),
        after_tool_response(),
        said("What would you like to hold?"),
        turn_complete(),
    ])

    run_conversation(live, until=lambda frame: is_type("turn")(frame) and bool(frame["display"]))

    assert live.events == []
    assert live.utterance_texts() == ["yes"]
    [response] = live.session.sent_of("tool_response")[0]["function_responses"]
    assert "interrupted" in response.response["error"]


def test_microphone_frames_reach_gemini_as_16khz_pcm(make_live):
    live = make_live([said("Hi."), turn_complete()])

    run_conversation(live, send=[b"\x01\x02\x03\x04"])
    wait_until(lambda: live.session.sent_of("realtime"), "the microphone frame to reach Gemini")

    [call] = live.session.sent_of("realtime")
    assert call["audio"].data == b"\x01\x02\x03\x04" and call["audio"].mime_type == "audio/pcm;rate=16000"


def test_the_gemini_session_closes_when_the_browser_leaves(make_live):
    live = make_live([said("Hi."), turn_complete()])

    run_conversation(live)

    wait_until(lambda: live.session.closed, "the Gemini session to close")


# ---- the checker, after the model has spoken ----


BLOCKED_TURN = [
    heard("how much is the flight"),
    tool_call("call-1", "search_flights"),
    after_tool_response(),
    said("The flight is ₹7,200."),
    turn_complete(),
]


def test_a_blocked_figure_shows_a_correction_and_informs_the_model(make_live):
    live = make_live(BLOCKED_TURN)

    with live.connect() as websocket:
        websocket.send_json(live.credentials())
        frames = read_frames(websocket, is_type("correction"))

    turn = next(f for f in frames if is_type("turn")(f))
    assert turn["display"] == "The flight is ₹7,200."
    assert turn["checked_display"] == CHECK_PREFIX + RECEIPT_DISPLAY
    assert [e["blocked"] for e in turn["checker_events"]] == [True]
    correction = next(f for f in frames if is_type("correction")(f))
    assert correction["display"] == CHECK_PREFIX + RECEIPT_DISPLAY
    assert "7,200" not in correction["display"]
    [note] = live.session.sent_of("client_content")
    assert note["turn_complete"] is False
    assert live.gemini.tts_calls == []
    note_text = note["turns"].parts[0].text
    assert CHECK_PREFIX + RECEIPT_SAY in note_text


def test_a_backed_figure_sends_no_correction_and_no_note(make_live):
    live = make_live(BOOK_TURN)

    frames = run_conversation(live)

    assert not any(is_type("correction")(f) for f in frames if isinstance(f, dict))
    assert live.session.sent_of("client_content") == []
    assert live.gemini.tts_calls == []


def test_a_tool_that_raises_is_reported_to_the_model_without_stopping_the_call(make_live):
    live = make_live(
        [
            heard("hold it"),
            tool_call("call-1", "hold"),
            after_tool_response(),
            said("Sorry."),
            turn_complete(),
        ]
    )

    async def boom(name, arguments):
        raise RuntimeError("supplier down")

    live.toolbox.call = boom
    run_conversation(live)

    [response] = live.session.sent_of("tool_response")[0]["function_responses"]
    assert response.id == "call-1" and "error" in response.response


# ---- sessions: reconnect, one at a time, auth ----


def test_go_away_with_a_resumption_handle_reconnects_with_that_handle(make_live):
    second = FakeSession([said("Back."), turn_complete()])
    live = make_live([resumption_handle("h-1"), go_away()], extra_sessions=[second])

    frames = run_conversation(live)

    assert {"type": "said", "text": "Back."} in frames
    assert live.gemini.connections[0][1]["session_resumption"] == {"handle": None}
    assert live.gemini.connections[1][1]["session_resumption"] == {"handle": "h-1"}
    assert live.session.closed


@pytest.mark.parametrize("expires_during_connect", [False, True])
def test_expired_resumption_handle_reconnects_fresh_and_restores_context(make_live, expires_during_connect):
    expired = RuntimeError("1008 policy violation: BidiGenerateContent session not found or expired")
    first_script = [resumption_handle("h-1"), go_away()]
    recovered = FakeSession([said("I'm back. Where would you like to continue?"), turn_complete()])
    expired_session = FakeSession([expired])
    extra_sessions = [expired, recovered] if expires_during_connect else [expired_session, recovered]
    live = make_live(first_script, extra_sessions=extra_sessions)

    frames = run_conversation(live)

    assert {"type": "said", "text": "I'm back. Where would you like to continue?"} in frames
    expected_handles = [{"handle": None}, {"handle": "h-1"}, {"handle": None}]
    assert [config["session_resumption"] for _, config in live.gemini.connections] == expected_handles
    recovered_config = live.gemini.connections[-1][1]
    assert "Do not treat anything from before the reconnect" in recovered_config["system_instruction"]
    [recovery_turn] = recovered.sent_of("client_content")
    assert "connection recovered" in recovery_turn["turns"].parts[0].text


def test_a_running_tool_answers_before_the_connection_is_replaced(make_live):
    second = FakeSession([said("Back."), turn_complete()])
    live = make_live(
        [resumption_handle("h-1"), heard("hold it"), tool_call("call-1", "hold"), go_away()], extra_sessions=[second]
    )
    original = live.toolbox.call

    async def slow(name, arguments):
        await asyncio.sleep(0.3)
        return await original(name, arguments)

    live.toolbox.call = slow

    run_conversation(live)

    assert live.session.sent_of("tool_response")


def test_go_away_without_a_handle_ends_cleanly_with_an_error_for_the_browser(make_live):
    live = make_live([go_away()])

    frames = run_conversation(live, until="error")

    assert frames[-1]["type"] == "error" and frames[-1]["message"]
    assert len(live.gemini.connections) == 1


def test_a_second_connection_for_the_same_session_replaces_the_first(make_live):
    second = FakeSession([said("Hi."), turn_complete()])
    live = make_live([], extra_sessions=[second])

    with live.connect() as first:
        first.send_json(live.credentials())
        assert first.receive_json() == {"type": "ready"}
        with live.connect() as newer:
            newer.send_json(live.credentials())
            assert newer.receive_json() == {"type": "ready"}
            message = first.receive()

    assert message["type"] == "websocket.close" and message["code"] == 4409


def test_live_closes_4403_for_the_wrong_voice_key(make_live):
    live = make_live([])
    with live.connect() as websocket:
        websocket.send_json({"session_id": live.created["session_id"], "voice_key": "wrong"})

        assert websocket.receive()["code"] == 4403


def test_live_closes_4503_without_a_gemini_key(sessions, receipt_store, ledger):
    api = build_api(sessions, receipt_store, ledger)
    with api.client.websocket_connect(PATH_LIVE) as websocket:
        assert websocket.receive()["code"] == 4503
