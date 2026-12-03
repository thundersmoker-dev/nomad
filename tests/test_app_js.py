"""The projector UI's script, run under node with stubbed browser APIs (skipped where node is absent)."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

HARNESS = Path(__file__).parent / "js" / "app_harness.js"
TIMEOUT_SECONDS = 30

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def run(scenario: str) -> dict:
    done = subprocess.run(
        ["node", str(HARNESS), scenario], capture_output=True, encoding="utf-8", timeout=TIMEOUT_SECONDS, check=True
    )
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_history_keeps_live_turn_and_formats_receipt_fares():
    result = run("conversation_history")
    assert result["turn"]["heard"] == "Show flights"
    assert result["turn"]["quotes"][0]["options"][0]["title"] == "IndiGo 6E 687"
    assert result["price"] == ["₹1,250.50", "Above available budget"]
    assert result["cleared"] == "[]"


def test_fragments_spoken_with_pauses_are_sent_as_one_request():
    result = run("fragments_join")

    assert [turn["transcript"] for turn in result["turns"]] == [
        "book the seven ten flight and casa calangute for three nights"
    ]


def test_words_said_while_a_reply_is_being_produced_are_sent_next_not_dropped():
    result = run("speech_while_busy")

    assert [turn["transcript"] for turn in result["turns"]] == ["book the flight", "and the hotel too"]
    assert result["busy"] is False and result["pending"] == []


def test_text_typed_while_busy_is_queued_and_the_box_is_cleared_only_once_it_is_safe():
    result = run("text_box_while_busy")

    assert [turn["transcript"] for turn in result["turns"]] == ["book the flight", "also the hotel"]


def test_a_browser_that_never_finishes_speaking_does_not_freeze_the_conversation():
    result = run("speech_never_ends")

    assert result["busy"] is False and result["speaking"] is False
    assert result["recognitionStarts"] >= 2  # listening resumed after the stalled reply


def test_a_lost_session_is_replaced_and_the_turn_retried_once():
    result = run("session_lost")

    assert result["sessions"] == 2
    assert [turn["session_id"] for turn in result["turns"]] == ["s1", "s2"]
    assert [turn["transcript"] for turn in result["turns"]] == ["book the flight", "book the flight"]
    assert result["spoken"] == ["ok reply"]


def test_an_unreachable_recognition_service_stops_the_restart_loop_and_says_so():
    result = run("recognition_network_error")

    assert result["recognitionStarts"] == 1  # the first start only; no restarts
    assert "text box" in result["status"] and "internet" in result["status"]
    assert result["indicator"] == "idle"


def test_start_can_be_pressed_again_to_begin_a_new_session():
    result = run("fragments_join")

    assert result["startLabel"] == "Restart" and result["startDisabled"] is False


def test_mode_picker_lists_only_the_modes_the_server_reports():
    assert run("picker_lists_server_modes")["options"] == ["browser", "cascade"]


def test_the_voice_query_parameter_preselects_an_available_mode():
    assert run("picker_preselects_query")["selected"] == "live"


def test_an_unavailable_voice_query_parameter_falls_back_to_browser_mode():
    result = run("picker_ignores_unavailable_query")

    assert result["selected"] == "browser" and result["options"] == ["browser"]


def test_cascade_authenticates_streams_mic_frames_and_sends_the_final_through_the_turn_path():
    result = run("cascade_turn_spoken")

    assert result["url"] == "ws://localhost:8000/api/voice/listen"
    assert json.loads(result["firstFrame"]) == {"session_id": "s1", "voice_key": "k1"}
    assert "bin:3200" in result["sent"]
    assert result["interimShown"] == "book the"
    assert [turn["transcript"] for turn in result["turns"]] == ["book the flight"]
    assert "Gemini" in result["status"]


def test_cascade_speaks_the_approved_reply_through_post_speech_and_play_wav():
    result = run("cascade_turn_spoken")

    assert result["speech"] == [{"session_id": "s1", "voice_key": "k1"}]  # credentials only, never text
    assert result["wavs"] == [44] and result["spoken"] == []


def test_cascade_falls_back_to_the_browser_voice_and_says_so_when_tts_fails():
    result = run("cascade_tts_fails")

    assert result["wavs"] == [] and result["spoken"] == ["ok reply"]
    assert "browser voice" in result["status"]


def test_cascade_pauses_the_transcriber_and_stops_forwarding_mic_frames_while_speaking():
    result = run("cascade_pause")

    assert result["framesSentWhileSpeaking"] == 0
    assert '{"type":"pause"}' in result["sent"]
    assert result["sent"][-1] == "bin:3200"  # forwarding resumed once the reply finished


def test_live_forwards_mic_frames_plays_model_audio_and_flushes_on_interruption():
    result = run("live_flow")

    assert result["url"] == "ws://localhost:8000/api/voice/live"
    assert result["sent"][1] == "bin:3200"
    assert result["pcm"] == [4800] and result["flushes"] >= 1
    assert result["indicatorWhilePlaying"] == "speaking"


def test_live_renders_transcripts_turn_snapshots_and_corrections():
    result = run("live_flow")

    assert result["heard"] == "how much is the flight" and result["said"] == "It is"
    assert result["reply"] == "The flight is Rs 5,000."
    assert "\u20b95,000" in result["sum"] and "\u2713" in result["sum"]
    assert result["corrected"] == "Let me check that. It is Rs 4,800."
    assert "corrected" in result["correctionStatus"]


def test_a_closed_live_socket_is_reported_and_stops_forwarding_audio():
    result = run("live_flow")

    assert "gone" in result["closedStatus"] and "Restart" in result["closedStatus"]
    assert result["closedIndicator"] == "idle"
    assert result["micStops"] == 1
    assert result["sent"].count("bin:3200") == 1  # the frame sent after the close was dropped


def test_end_voice_button_stops_the_microphone_and_keeps_the_trip_visible():
    result = run("live_end_voice")
    assert result["micStops"] == 1
    assert result["sent"].count("bin:3200") == 1
    assert result["indicator"] == "idle"
    assert result["reply"] == "Trip ready." and "5,000" in result["sum"]


def test_downsampling_handles_common_input_rates_into_100ms_frames():
    result = run("downsample")

    for rate in ("48000", "44100", "16000"):
        assert result[rate]["frames"] == 20 and result[rate]["frameBytes"] == 3200
        assert abs(result[rate]["samplesPer100ms"] - 1600) <= 1
        assert abs(result[rate]["level"] - 0.5) < 1e-6


def test_the_voice_query_parameter_beats_the_default_option_the_page_ships_with():
    assert run("picker_query_beats_default_option")["selected"] == "live"


def test_a_flush_ends_a_wav_reply_that_was_playing():
    result = run("player_flush_resolves_wav")

    assert result["resolved"] is True


def test_typing_only_starts_after_the_delay_and_stops_on_flush():
    result = run("player_thinking_taps")
    assert result["early"] == 0
    assert 0 < result["peak"] < 0.02
    assert result["stopped"] and result["stoppedAt"] == result["final"]


def test_live_room_tone_is_quiet_and_stops_with_the_scheduled_speech():
    result = run("player_live_room_tone")
    assert result["silent"] and result["stopped"]
    assert 0 < result["variation"] < 0.003
    assert result["schedule"] == [1, 1.1, 1.05]
    assert result["levels"][-2:] == [False, True]


def test_restarting_during_a_spoken_reply_does_not_leave_the_new_session_deaf():
    result = run("cascade_restart_mid_reply")

    assert [turn["transcript"] for turn in result["turns"]] == ["book the flight", "and the hotel"]
    assert [turn["session_id"] for turn in result["turns"]] == ["s1", "s2"]


def test_the_servers_error_text_survives_the_normal_close_that_follows_it():
    result = run("live_error_then_close")

    assert "Press Restart to talk again" in result["closedStatus"]
