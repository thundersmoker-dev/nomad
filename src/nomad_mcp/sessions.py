"""Sandboxes, profiles and the trusted-utterance store, plus the pure confirmation rule.

The confirmation rule is the safety core: the agent can only quote words the traveller really
said, and those words are written by code the agent cannot call (the voice shell, or MCP elicitation).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum

from nomad_mcp.constants import ErrorCode, PreferenceKey, Status, UtteranceSource
from nomad_mcp.db import DEFAULT_CLOCK, Clock, NomadConnection, from_iso, transaction

_TOKEN_BYTES = 24
_SESSION_ID_BYTES = 8
_APOSTROPHES = "'’‘`"
_NON_WORD = re.compile(r"[^\w]+|_+")

# A confirmation must be a short, plain yes: every word of it comes from these closed sets, so
# "yes, show me beach hotels too" or "I won't book it" never reads as consent (fail closed).
# "keep it" is a decline for knock-on follow-ups, so it is a negation, never a yes.
_YES_WORDS = frozenset(
    "yes yeah yep yup yea sure ok okay confirm confirmed proceed ahead book do definitely absolutely certainly".split()
)
_FILLER_WORDS = frozenset(
    "please thanks thank you it that this those them one ones the and now go make move change swap "
    "right thats lets let good great fine perfect correct alright".split()
)
# Only a change that cancels something may be answered with "cancel it"; for a hold it is a refusal.
_CANCEL_WORDS = frozenset({"cancel", "drop", "remove"})
_NEGATING_PHRASES = (
    "no", "nope", "nah", "never", "not", "dont", "do not", "wont", "cant", "cannot", "isnt", "didnt",
    "shouldnt", "wouldnt", "couldnt", "wait", "stop", "not yet", "keep it", "leave it", "never mind",
)  # fmt: skip


class SessionError(ValueError):
    """The request names no usable sandbox."""


# ---- tokens ----------------------------------------------------------------------------


def new_token() -> str:
    return secrets.token_urlsafe(_TOKEN_BYTES)


def hash_token(token: str) -> str:
    """Tokens are stored only as sha256 so a database leak cannot be replayed."""
    if not isinstance(token, str) or not token:
        raise ValueError("token must be a non-empty string")
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def token_matches(token: str, token_hash: str) -> bool:
    if not isinstance(token, str) or not token:
        return False
    return hmac.compare_digest(hash_token(token), token_hash)


# ---- the confirmation rule (pure) ------------------------------------------------------


@dataclass(frozen=True)
class Utterance:
    text: str
    source: str
    created_at: str
    id: int = 0
    used_by: str | None = None  # the hold or change this utterance already confirmed


@dataclass(frozen=True)
class ConfirmationSubject:
    """What is being confirmed: a hold or a proposed change."""

    token_hash: str
    status: str
    created_at: str
    expires_at: str
    cancels: bool = False  # True when saying "cancel it" is a way of agreeing to it


class ConfirmationReason(str, Enum):
    OK = "ok"
    TOKEN_MISMATCH = "token_mismatch"
    NOT_ACTIVE = "not_active"
    EXPIRED = "expired"
    EMPTY_TEXT = "empty_text"
    NO_UTTERANCE = "no_utterance"
    NEGATED = "negated"
    NOT_AFFIRMATIVE = "not_affirmative"
    NOT_QUOTED = "not_quoted"


_ERROR_CODE_BY_REASON = {
    ConfirmationReason.TOKEN_MISMATCH: ErrorCode.TOKEN_INVALID,
    ConfirmationReason.NOT_ACTIVE: ErrorCode.TOKEN_INVALID,
    ConfirmationReason.EXPIRED: ErrorCode.HOLD_EXPIRED,
    ConfirmationReason.EMPTY_TEXT: ErrorCode.CONFIRMATION_REQUIRED,
    ConfirmationReason.NO_UTTERANCE: ErrorCode.CONFIRMATION_REQUIRED,
    ConfirmationReason.NEGATED: ErrorCode.CONFIRMATION_REQUIRED,
    ConfirmationReason.NOT_AFFIRMATIVE: ErrorCode.CONFIRMATION_REQUIRED,
    ConfirmationReason.NOT_QUOTED: ErrorCode.CONFIRMATION_REQUIRED,
}


@dataclass(frozen=True)
class ConfirmationResult:
    reason: ConfirmationReason
    utterance: Utterance | None = None

    @property
    def valid(self) -> bool:
        return self.reason is ConfirmationReason.OK

    @property
    def error_code(self) -> str | None:
        return _ERROR_CODE_BY_REASON.get(self.reason)

    @property
    def traveller_has_not_spoken(self) -> bool:
        """True when no words exist to judge, so asking the traveller (elicitation) could help."""
        return self.reason is ConfirmationReason.NO_UTTERANCE


def normalise(text: str) -> str:
    """Lowercase, apostrophes dropped ("don't" -> "dont"), other punctuation to single spaces."""
    for apostrophe in _APOSTROPHES:
        text = text.replace(apostrophe, "")
    return _NON_WORD.sub(" ", text.lower()).strip()


def is_valid_confirmation(
    *,
    subject: ConfirmationSubject,
    token: str,
    confirmation_text: str,
    utterances: Sequence[Utterance],
    now: str,
) -> ConfirmationResult:
    """Decide whether the traveller really confirmed `subject`. Burns nothing; callers burn on success.

    Only the traveller's most recent unused words after the subject was created count, so a later
    "wait, stop" overrides an earlier "yes", and one "yes" can confirm exactly one action.
    """
    if subject is None or token is None or confirmation_text is None or utterances is None or now is None:
        raise ValueError("subject, token, confirmation_text, utterances and now are all required")

    if not token_matches(token, subject.token_hash):
        return ConfirmationResult(ConfirmationReason.TOKEN_MISMATCH)
    if subject.status == Status.EXPIRED:
        return ConfirmationResult(ConfirmationReason.EXPIRED)
    if subject.status != Status.ACTIVE:
        return ConfirmationResult(ConfirmationReason.NOT_ACTIVE)
    if from_iso(now) > from_iso(subject.expires_at):
        return ConfirmationResult(ConfirmationReason.EXPIRED)

    quoted = normalise(confirmation_text)
    if not quoted:
        return ConfirmationResult(ConfirmationReason.EMPTY_TEXT)

    spoken_since = [u for u in utterances if u.used_by is None and u.created_at > subject.created_at]
    if not spoken_since:
        return ConfirmationResult(ConfirmationReason.NO_UTTERANCE)
    latest = max(spoken_since, key=lambda u: u.created_at)
    heard = normalise(latest.text)

    if _mentions_any(heard, _NEGATING_PHRASES):
        return ConfirmationResult(ConfirmationReason.NEGATED, latest)
    if not is_plain_yes(heard, cancels=subject.cancels):
        return ConfirmationResult(ConfirmationReason.NOT_AFFIRMATIVE, latest)
    if quoted not in heard:
        return ConfirmationResult(ConfirmationReason.NOT_QUOTED, latest)
    return ConfirmationResult(ConfirmationReason.OK, latest)


def is_plain_yes(normalised: str, *, cancels: bool) -> bool:
    """True when every word is a yes or a filler word and at least one is a yes."""
    yes_words = _YES_WORDS | (_CANCEL_WORDS if cancels else frozenset())
    words = normalised.split()
    return bool(words) and all(w in yes_words or w in _FILLER_WORDS for w in words) and any(w in yes_words for w in words)


def is_decline(text: str) -> bool:
    """True when the traveller's words refuse or postpone, so whatever is waiting on a yes can go."""
    return _mentions_any(normalise(text), _NEGATING_PHRASES)


def _mentions_any(normalised: str, phrases: Sequence[str]) -> bool:
    return any(re.search(rf"\b{re.escape(phrase)}\b", normalised) for phrase in phrases)


# ---- stores ----------------------------------------------------------------------------


@dataclass(frozen=True)
class NewSession:
    session_id: str
    mcp_token: str
    voice_key: str


@dataclass(frozen=True)
class Profile:
    session_id: str
    home_city: str | None = None
    preferences: Mapping[str, object] = field(default_factory=dict)


class SessionStore:
    def __init__(self, conn: NomadConnection, clock: Clock | None = None) -> None:
        if conn is None:
            raise ValueError("conn is required")
        self._conn = conn
        self._clock = clock or DEFAULT_CLOCK

    # ---- sandboxes ----

    def create_session(self, flight_source: str | None = None) -> NewSession:
        """A fresh sandbox with a bearer token for the agent's MCP link and a key for the voice shell."""
        session_id = secrets.token_hex(_SESSION_ID_BYTES)
        mcp_token, voice_key = new_token(), new_token()
        with transaction(self._conn):
            self._conn.execute(
                "INSERT INTO sessions (id, token_hash, voice_key_hash, created_at) VALUES (?, ?, ?, ?)",
                (session_id, hash_token(mcp_token), hash_token(voice_key), self._clock.now_iso()),
            )
            if flight_source is not None:
                self._conn.execute(
                    "INSERT INTO session_flight_sources (session_id, source) VALUES (?, ?)", (session_id, flight_source),
                )
        return NewSession(session_id, mcp_token, voice_key)

    def flight_source(self, session_id: str) -> str | None:
        with self._conn.lock:
            row = self._conn.execute(
                "SELECT source FROM session_flight_sources WHERE session_id = ?", (session_id,),
            ).fetchone()
        return row["source"] if row else None

    def resolve(self, *, bearer_token: str | None, mcp_session_id: str | None) -> str:
        """Bearer token first; otherwise a sandbox keyed by the mcp-session-id header.

        A bearer token that matches nothing is an error, not a silent fallback: a client that
        believes it is authenticated must not end up in someone else's blank sandbox.
        """
        if bearer_token:
            session_id = self._session_id_for_token(bearer_token)
            if session_id is None:
                raise SessionError("bearer token does not match any session")
            return session_id
        if mcp_session_id and mcp_session_id.strip():
            return self._get_or_create_by_mcp_key(mcp_session_id.strip())
        raise SessionError("request carries neither a bearer token nor an mcp-session-id")

    def exists(self, session_id: str) -> bool:
        _require_text(session_id, "session_id")
        with self._conn.lock:
            row = self._conn.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return row is not None

    def verify_voice_key(self, session_id: str, voice_key: str) -> bool:
        _require_text(session_id, "session_id")
        if not isinstance(voice_key, str) or not voice_key:
            return False
        with self._conn.lock:
            row = self._conn.execute(
                "SELECT voice_key_hash FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
        return row is not None and row["voice_key_hash"] is not None and token_matches(voice_key, row["voice_key_hash"])

    # ---- profiles ----

    def get_profile(self, session_id: str) -> Profile:
        self._require_existing(session_id)
        with self._conn.lock:
            row = self._conn.execute(
                "SELECT home_city, preferences_json FROM profiles WHERE session_id = ?", (session_id,)
            ).fetchone()
        if row is None:
            return Profile(session_id)
        return Profile(session_id, row["home_city"], json.loads(row["preferences_json"]))

    def update_profile(
        self,
        session_id: str,
        *,
        home_city: str | None = None,
        preferences: Mapping[str, object] | None = None,
    ) -> Profile:
        """Merge new values over the profile. Budget lives in the ledger (Ledger.set_budget)."""
        self._require_existing(session_id)
        if home_city is not None:
            _require_text(home_city, "home_city")
        if preferences is not None:
            _validate_preferences(preferences)
        with transaction(self._conn):
            current = self.get_profile(session_id)
            merged = {**current.preferences, **(preferences or {})}
            self._conn.execute(
                "INSERT INTO profiles (session_id, home_city, preferences_json, updated_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(session_id) DO UPDATE SET "
                "home_city = excluded.home_city, preferences_json = excluded.preferences_json, "
                "updated_at = excluded.updated_at",
                (session_id, home_city or current.home_city, json.dumps(merged, sort_keys=True), self._clock.now_iso()),
            )
        return self.get_profile(session_id)

    # ---- trusted utterances ----

    def record_utterance(self, session_id: str, text: str, source: str) -> Utterance:
        """Only the voice shell and MCP elicitation may call this; no MCP tool exposes it."""
        self._require_existing(session_id)
        _require_text(text, "text")
        if source not in UtteranceSource.ALL:
            raise ValueError(f"source must be one of {UtteranceSource.ALL}, got {source!r}")
        created_at = self._clock.now_iso()
        with transaction(self._conn):
            cursor = self._conn.execute(
                "INSERT INTO utterances (session_id, text, source, created_at) VALUES (?, ?, ?, ?)",
                (session_id, text, source, created_at),
            )
        return Utterance(text, source, created_at, id=cursor.lastrowid)

    def utterances(self, session_id: str) -> list[Utterance]:
        """Everything the traveller said in this session, oldest first."""
        self._require_existing(session_id)
        with self._conn.lock:
            rows = self._conn.execute(
                "SELECT id, text, source, created_at, used_by FROM utterances WHERE session_id = ? ORDER BY id",
                (session_id,),
            ).fetchall()
        return [Utterance(r["text"], r["source"], r["created_at"], r["id"], r["used_by"]) for r in rows]

    def burn_utterance(self, utterance_id: int, subject_id: str) -> bool:
        """Mark a yes as spent on `subject_id`. False if it was already spent: it cannot confirm twice."""
        _require_text(subject_id, "subject_id")
        with transaction(self._conn):
            cursor = self._conn.execute(
                "UPDATE utterances SET used_by = ? WHERE id = ? AND used_by IS NULL", (subject_id, utterance_id)
            )
        return cursor.rowcount == 1

    # ---- internals ----

    def _session_id_for_token(self, token: str) -> str | None:
        with self._conn.lock:
            row = self._conn.execute(
                "SELECT id FROM sessions WHERE token_hash = ?", (hash_token(token),)
            ).fetchone()
        return None if row is None else row["id"]

    def _get_or_create_by_mcp_key(self, mcp_key: str) -> str:
        with transaction(self._conn):
            row = self._conn.execute("SELECT id FROM sessions WHERE mcp_key = ?", (mcp_key,)).fetchone()
            if row is not None:
                return row["id"]
            session_id = secrets.token_hex(_SESSION_ID_BYTES)
            self._conn.execute(
                "INSERT INTO sessions (id, mcp_key, created_at) VALUES (?, ?, ?)",
                (session_id, mcp_key, self._clock.now_iso()),
            )
            return session_id

    def _require_existing(self, session_id: str) -> None:
        if not self.exists(session_id):
            raise SessionError(f"unknown session {session_id!r}")


def _require_text(value: object, name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")


def _validate_preferences(preferences: Mapping[str, object]) -> None:
    allowed = {
        PreferenceKey.SEAT: str,
        PreferenceKey.MEAL: str,
        PreferenceKey.NO_RED_EYE: bool,
        PreferenceKey.LOYALTY: dict,
    }
    for key, value in preferences.items():
        if key not in allowed:
            raise ValueError(f"unknown preference {key!r}; allowed: {', '.join(allowed)}")
        if not isinstance(value, allowed[key]):
            raise ValueError(f"preference {key!r} must be {allowed[key].__name__}, got {value!r}")
    loyalty = preferences.get(PreferenceKey.LOYALTY, {})
    if not all(isinstance(airline, str) and isinstance(number, str) for airline, number in loyalty.items()):
        raise ValueError("loyalty must map airline name to membership number (both strings)")
