"""Settings from the environment (see .env.example)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from nomad_mcp.constants import DUFFEL_TEST_TOKEN_PREFIX, AgentName, FlightsSource

# A model a brand-new free key can call. Google has stopped serving the 2.5 models to new keys and
# reroutes them on 1 December 2026; check https://ai.google.dev/gemini-api/docs/models if this 404s.
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
# The voice modes that stream audio through the server (see voice/audio.py and voice/live.py).
DEFAULT_GEMINI_LIVE_MODEL = "gemini-3.8-live"
DEFAULT_GEMINI_TRANSCRIBE_MODEL = "gemini-3.5-transcribe-live"
DEFAULT_GEMINI_TTS_MODEL = "gemini-3.8-flash-lite-tts"
DEFAULT_GEMINI_TTS_VOICE = "Kore"
# "Friday" means the traveller's Friday, not the server's: free hosts run in UTC.
TRAVELLER_TIMEZONE = "Asia/Kolkata"
DEFAULT_DATABASE_PATH = "./nomad.db"
DEFAULT_HOLD_MINUTES = 10
DEFAULT_PORT = 8000

_TRUE_WORDS = ("1", "true", "yes", "on")
_FALSE_WORDS = ("0", "false", "no", "off", "")


def traveller_today() -> date:
    return datetime.now(ZoneInfo(TRAVELLER_TIMEZONE)).date()


class ConfigError(ValueError):
    """The environment cannot start a safe server; refuse rather than guess."""


@dataclass(frozen=True)
class Settings:
    gemini_api_key: str | None
    gemini_model: str
    agent: str
    openai_compat_base_url: str | None
    openai_compat_api_key: str | None
    openai_compat_model: str | None
    duffel_token: str | None
    serpapi_key: str | None
    flights_source: str
    receipt_signing_key: str | None
    database_path: str
    hold_minutes: int
    allow_unverified_confirmation: bool
    plant_misquote_turn: int | None
    public_base_url: str
    port: int
    gemini_live_model: str = DEFAULT_GEMINI_LIVE_MODEL
    gemini_transcribe_model: str = DEFAULT_GEMINI_TRANSCRIBE_MODEL
    gemini_tts_model: str = DEFAULT_GEMINI_TTS_MODEL
    gemini_tts_voice: str = DEFAULT_GEMINI_TTS_VOICE
    gmail_user: str | None = field(default=None, repr=False)
    gmail_app_password: str | None = field(default=None, repr=False)
    brevo_api_key: str | None = field(default=None, repr=False)
    brevo_sender_email: str | None = field(default=None, repr=False)


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Build Settings from `env`, or from the process environment plus a local .env file."""
    if env is None:
        load_dotenv()
        env = os.environ

    gemini_api_key = _text(env, "GEMINI_API_KEY")
    serpapi_key = _text(env, "SERPAPI_KEY")
    flights_source = _choice(env, "FLIGHTS_SOURCE", (*FlightsSource.ALL, "auto"), "auto")
    if flights_source == "auto":
        flights_source = FlightsSource.SERPAPI if serpapi_key else FlightsSource.SIMULATED
    port = _positive_int(env, "PORT", DEFAULT_PORT)
    settings = Settings(
        gemini_api_key=gemini_api_key,
        gemini_model=_text(env, "GEMINI_MODEL") or DEFAULT_GEMINI_MODEL,
        agent=_agent(env, has_gemini_key=gemini_api_key is not None),
        openai_compat_base_url=_text(env, "OPENAI_COMPAT_BASE_URL"),
        openai_compat_api_key=_text(env, "OPENAI_COMPAT_API_KEY"),
        openai_compat_model=_text(env, "OPENAI_COMPAT_MODEL"),
        duffel_token=_text(env, "DUFFEL_TOKEN"),
        serpapi_key=serpapi_key,
        flights_source=flights_source,
        receipt_signing_key=_text(env, "RECEIPT_SIGNING_KEY"),
        database_path=_text(env, "DATABASE_PATH") or DEFAULT_DATABASE_PATH,
        hold_minutes=_positive_int(env, "HOLD_MINUTES", DEFAULT_HOLD_MINUTES),
        allow_unverified_confirmation=_boolean(env, "ALLOW_UNVERIFIED_CONFIRMATION"),
        plant_misquote_turn=_optional_positive_int(env, "PLANT_MISQUOTE_TURN"),
        public_base_url=_text(env, "PUBLIC_BASE_URL") or f"http://localhost:{port}",
        port=port,
        gemini_live_model=_text(env, "GEMINI_LIVE_MODEL") or DEFAULT_GEMINI_LIVE_MODEL,
        gemini_transcribe_model=_text(env, "GEMINI_TRANSCRIBE_MODEL") or DEFAULT_GEMINI_TRANSCRIBE_MODEL,
        gemini_tts_model=_text(env, "GEMINI_TTS_MODEL") or DEFAULT_GEMINI_TTS_MODEL,
        gemini_tts_voice=_text(env, "GEMINI_TTS_VOICE") or DEFAULT_GEMINI_TTS_VOICE,
        gmail_user=_text(env, "GMAIL_USER"),
        gmail_app_password=_text(env, "GMAIL_APP_PASSWORD"),
        brevo_api_key=_text(env, "BREVO_API_KEY"),
        brevo_sender_email=_text(env, "BREVO_SENDER_EMAIL"),
    )
    _require_consistent(settings)
    return settings


def _require_consistent(settings: Settings) -> None:
    if settings.agent == AgentName.GEMINI and settings.gemini_api_key is None:
        raise ConfigError("AGENT=gemini needs GEMINI_API_KEY (or set AGENT=rules to run keyless)")
    if settings.agent == AgentName.OPENAI_COMPAT and not (
        settings.openai_compat_base_url and settings.openai_compat_model
    ):
        raise ConfigError("AGENT=openai_compat needs OPENAI_COMPAT_BASE_URL and OPENAI_COMPAT_MODEL")
    if settings.flights_source == FlightsSource.DUFFEL:
        token = settings.duffel_token
        if token is None or not token.startswith(DUFFEL_TEST_TOKEN_PREFIX):
            raise ConfigError(
                f"FLIGHTS_SOURCE=duffel needs a test-mode DUFFEL_TOKEN starting with "
                f"{DUFFEL_TEST_TOKEN_PREFIX!r}; live tokens are refused"
            )
    if settings.flights_source == FlightsSource.SERPAPI and settings.serpapi_key is None:
        raise ConfigError("FLIGHTS_SOURCE=serpapi needs SERPAPI_KEY (free key: https://serpapi.com)")


def _agent(env: Mapping[str, str], *, has_gemini_key: bool) -> str:
    default = AgentName.GEMINI if has_gemini_key else AgentName.RULES
    return _choice(env, "AGENT", AgentName.ALL, default)


def _text(env: Mapping[str, str], name: str) -> str | None:
    value = env.get(name)
    if value is None or not value.strip():
        return None
    return value.strip()


def _choice(env: Mapping[str, str], name: str, allowed: tuple[str, ...], default: str) -> str:
    value = _text(env, name)
    if value is None:
        return default
    value = value.lower()
    if value not in allowed:
        raise ConfigError(f"{name}={value!r} is not one of {', '.join(allowed)}")
    return value


def _boolean(env: Mapping[str, str], name: str) -> bool:
    raw = (env.get(name) or "").strip().lower()
    if raw in _TRUE_WORDS:
        return True
    if raw in _FALSE_WORDS:
        return False
    raise ConfigError(f"{name}={raw!r} is not a boolean (use true or false)")


def _positive_int(env: Mapping[str, str], name: str, default: int) -> int:
    value = _optional_positive_int(env, name)
    return default if value is None else value


def _optional_positive_int(env: Mapping[str, str], name: str) -> int | None:
    raw = _text(env, name)
    if raw is None:
        return None
    try:
        value = int(raw)
    except ValueError as error:
        raise ConfigError(f"{name}={raw!r} is not an integer") from error
    if value <= 0:
        raise ConfigError(f"{name} must be positive, got {value}")
    return value
