from datetime import UTC, date, datetime

import pytest

from nomad_mcp import config
from nomad_mcp.config import DEFAULT_GEMINI_MODEL, ConfigError, load_settings
from nomad_mcp.constants import AgentName, FlightsSource


def test_no_keys_means_rules_agent_and_safe_defaults():
    settings = load_settings({})
    assert settings.agent == AgentName.RULES
    assert settings.flights_source == FlightsSource.SIMULATED
    assert settings.hold_minutes == 10
    assert settings.allow_unverified_confirmation is False
    assert settings.plant_misquote_turn is None
    assert settings.port == 8000
    assert settings.public_base_url == "http://localhost:8000"
    assert settings.database_path == "./nomad.db"


def test_auto_prefers_serpapi_when_configured_and_respects_explicit_simulated():
    assert load_settings({"SERPAPI_KEY": "key"}).flights_source == FlightsSource.SERPAPI
    assert load_settings({"FLIGHTS_SOURCE": "auto"}).flights_source == FlightsSource.SIMULATED
    assert load_settings({"SERPAPI_KEY": "key", "FLIGHTS_SOURCE": "simulated"}).flights_source == FlightsSource.SIMULATED


def test_gemini_key_selects_gemini_by_default():
    settings = load_settings({"GEMINI_API_KEY": "k"})
    assert settings.agent == AgentName.GEMINI
    assert settings.gemini_model == DEFAULT_GEMINI_MODEL


def test_explicit_rules_wins_over_a_gemini_key():
    assert load_settings({"GEMINI_API_KEY": "k", "AGENT": "rules"}).agent == AgentName.RULES


def test_gemini_agent_without_key_is_refused():
    with pytest.raises(ConfigError):
        load_settings({"AGENT": "gemini"})


def test_openai_compat_needs_base_url_and_model():
    with pytest.raises(ConfigError):
        load_settings({"AGENT": "openai_compat", "OPENAI_COMPAT_BASE_URL": "http://localhost:11434/v1"})
    settings = load_settings(
        {"AGENT": "openai_compat", "OPENAI_COMPAT_BASE_URL": "http://localhost:11434/v1", "OPENAI_COMPAT_MODEL": "llama3"}
    )
    assert settings.openai_compat_api_key is None


def test_unknown_agent_is_refused():
    with pytest.raises(ConfigError):
        load_settings({"AGENT": "skynet"})


def test_duffel_requires_a_test_token():
    with pytest.raises(ConfigError):
        load_settings({"FLIGHTS_SOURCE": "duffel"})
    with pytest.raises(ConfigError):
        load_settings({"FLIGHTS_SOURCE": "duffel", "DUFFEL_TOKEN": "duffel_live_abc"})
    assert load_settings({"FLIGHTS_SOURCE": "duffel", "DUFFEL_TOKEN": "duffel_test_abc"}).duffel_token == "duffel_test_abc"


@pytest.mark.parametrize(("raw", "expected"), [("true", True), ("1", True), ("false", False), ("", False)])
def test_unverified_confirmation_flag(raw, expected):
    assert load_settings({"ALLOW_UNVERIFIED_CONFIRMATION": raw}).allow_unverified_confirmation is expected


def test_garbled_boolean_is_refused_rather_than_read_as_false():
    with pytest.raises(ConfigError):
        load_settings({"ALLOW_UNVERIFIED_CONFIRMATION": "maybe"})


def test_plant_misquote_turn_parses_and_empty_is_off():
    assert load_settings({"PLANT_MISQUOTE_TURN": "2"}).plant_misquote_turn == 2
    assert load_settings({"PLANT_MISQUOTE_TURN": ""}).plant_misquote_turn is None


@pytest.mark.parametrize("name", ["PLANT_MISQUOTE_TURN", "HOLD_MINUTES", "PORT"])
@pytest.mark.parametrize("bad", ["abc", "0", "-3"])
def test_bad_numbers_are_refused(name, bad):
    with pytest.raises(ConfigError):
        load_settings({name: bad})


def test_public_base_url_follows_port_unless_set():
    assert load_settings({"PORT": "9001"}).public_base_url == "http://localhost:9001"
    assert load_settings({"PUBLIC_BASE_URL": "https://demo.example"}).public_base_url == "https://demo.example"


def test_the_traveller_calendar_is_indian_not_the_servers(monkeypatch):
    class LateEveningInUtc(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 25, 20, 0, tzinfo=UTC).astimezone(tz)  # 01:30 on the 26th in India

    monkeypatch.setattr(config, "datetime", LateEveningInUtc)

    assert config.traveller_today() == date(2026, 11, 26)


def test_gemini_voice_models_have_defaults_and_can_be_overridden():
    defaults = load_settings({})
    assert (defaults.gemini_live_model, defaults.gemini_transcribe_model) == ("gemini-3.8-live", "gemini-3.5-transcribe-live")
    assert (defaults.gemini_tts_model, defaults.gemini_tts_voice) == ("gemini-3.8-flash-lite-tts", "Kore")

    custom = load_settings(
        {"GEMINI_LIVE_MODEL": "a", "GEMINI_TRANSCRIBE_MODEL": "b", "GEMINI_TTS_MODEL": "c", "GEMINI_TTS_VOICE": "Puck"}
    )
    assert (custom.gemini_live_model, custom.gemini_transcribe_model) == ("a", "b")
    assert (custom.gemini_tts_model, custom.gemini_tts_voice) == ("c", "Puck")



def test_serpapi_flights_need_a_key():
    with pytest.raises(ConfigError, match="SERPAPI_KEY"):
        load_settings({"AGENT": "rules", "FLIGHTS_SOURCE": "serpapi"})
    assert load_settings({"AGENT": "rules", "FLIGHTS_SOURCE": "serpapi", "SERPAPI_KEY": "k"}).serpapi_key == "k"
