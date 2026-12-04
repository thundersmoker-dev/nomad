"""The trusted voice shell: the only place the traveller's words and the agent's words meet.

For every turn it (1) records what the traveller said as a trusted utterance, (2) lets the
untrusted agent answer, (3) optionally plants a misquote for the demo, (4) checks every rupee
figure in the answer against the session's signed receipts, and (5) speaks the answer only if it
passes. A reply with an unbacked figure is replaced by the latest receipt's own sentence.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from nomad_mcp.constants import ReceiptKind, UtteranceSource
from nomad_mcp.ledger import Ledger
from nomad_mcp.receipts import Receipt, ReceiptStore
from nomad_mcp.sessions import NewSession, SessionStore
from nomad_mcp.voice.agent import Agent, AgentSession
from nomad_mcp.voice.checker import Amount, check, extract_amounts, plant_misquote
from nomad_mcp.voice.delivery import EMAIL_PATTERN, ItineraryDelivery, ItinerarySender
from nomad_mcp.voice.prompts import AGENT_FAILURE_SAY, CHECK_PREFIX, NO_RECEIPT_SAY, VOICE_ENDED_SAY, wants_to_end_voice

logger = logging.getLogger(__name__)

MAX_TRANSCRIPT_CHARS = 1000  # a spoken sentence, not a document; keeps prompt-stuffing out


class VoiceAuthError(PermissionError):
    """The session id and voice key do not match a session."""


class VoiceSessionGone(LookupError):
    """The session exists but this process no longer holds its agent link (server restarted)."""


class VoiceInputError(ValueError):
    """The request is malformed."""


@dataclass
class _Runtime:
    mcp_token: str
    plant_turn: int | None
    amount_replies: int = 0
    last_say: str = ""  # the one reply /api/voice/speech may voice: whatever the checker last approved
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)  # one turn at a time per traveller
    delivery: ItineraryDelivery | None = None


class VoiceShell:
    def __init__(
        self,
        *,
        sessions: SessionStore,
        receipts: ReceiptStore,
        ledger: Ledger,
        itinerary_view: Callable[[str], Any],
        agent: Agent,
        default_plant_turn: int | None = None,
        email_sender: ItinerarySender | None = None,
    ) -> None:
        if None in (sessions, receipts, ledger, itinerary_view, agent):
            raise ValueError("sessions, receipts, ledger, itinerary_view and agent are required")
        self._sessions = sessions
        self._receipts = receipts
        self._ledger = ledger
        self._itinerary_view = itinerary_view
        self._agent = agent
        self._default_plant_turn = _validated_plant_turn(default_plant_turn)
        self._runtimes: dict[str, _Runtime] = {}
        self._email_sender = email_sender

    def start_session(
        self, plant_misquote_turn: int | None = None, email: object = None, flight_source: str | None = None,
    ) -> NewSession:
        plant_turn = _validated_plant_turn(plant_misquote_turn) or self._default_plant_turn
        delivery = None
        if email is not None:
            if not isinstance(email, str) or len(email) > 254 or not EMAIL_PATTERN.fullmatch(email):
                raise VoiceInputError("Enter a valid email address.")
            delivery = ItineraryDelivery(email, self._email_sender)
        created = self._sessions.create_session(flight_source)
        self._runtimes[created.session_id] = _Runtime(created.mcp_token, plant_turn, delivery=delivery)
        return created

    def has_delivery(self, session_id: str) -> bool:
        return self._runtime(session_id).delivery is not None

    def handles_delivery(self, session_id: str, transcript: str) -> bool:
        delivery = self._runtime(session_id).delivery
        return delivery is not None and delivery.intent(transcript) is not None

    async def delivery_reply(self, session_id: str, transcript: str) -> str | None:
        delivery = self._runtime(session_id).delivery
        if delivery is None:
            return None
        return await delivery.respond(transcript, lambda: self._itinerary_view(session_id))

    def authenticate(self, session_id: str, voice_key: str) -> AgentSession:
        """The credentials the live bridge needs once the traveller has proved the voice key."""
        runtime = self._authenticate(session_id, voice_key)
        return AgentSession(session_id, runtime.mcp_token)

    def record_heard(self, session_id: str, text: str) -> str:
        """Record words the traveller spoke as a trusted utterance; returns its timestamp."""
        utterance = self._sessions.record_utterance(session_id, _validated_transcript(text), UtteranceSource.VOICE_SHELL)
        return utterance.created_at

    def guard_spoken(self, session_id: str, text: str, *, since: str) -> dict[str, Any]:
        """Check words the model has already spoken aloud (no planted misquote: that is a text-agent demo).

        The snapshot's say/display are the words themselves when every figure is backed, otherwise
        the latest receipt's own sentence, which the caller must speak as the correction.
        """
        runtime = self._runtime(session_id)
        say, display, events = self._check(session_id, text, since=since)
        runtime.last_say = say
        return self._snapshot(session_id, say, display, events)

    def last_say(self, session_id: str, voice_key: str) -> str | None:
        """The last checker-approved reply, or None before the first turn."""
        return self._authenticate(session_id, voice_key).last_say or None

    async def turn(self, session_id: str, voice_key: str, transcript: str) -> dict[str, Any]:
        runtime = self._authenticate(session_id, voice_key)
        text = _validated_transcript(transcript)
        async with runtime.lock:
            if wants_to_end_voice(text):
                runtime.last_say = VOICE_ENDED_SAY
                return {**self._snapshot(session_id, VOICE_ENDED_SAY, VOICE_ENDED_SAY, []), "end_voice": True}
            heard = self._sessions.record_utterance(session_id, text, UtteranceSource.VOICE_SHELL)
            reply = await self.delivery_reply(session_id, text)
            if reply is None:
                reply = await self._ask_agent(AgentSession(session_id, runtime.mcp_token), text)
            cancellations = [
                receipt for receipt in self._receipts.for_session(session_id)
                if receipt.kind == ReceiptKind.CHANGE and receipt.created_at >= heard.created_at
                and (" is cancelled with " in receipt.say or " are cancelled with " in receipt.say)
                and "the old booking is cancelled" not in receipt.say
            ]
            if cancellations and (len(cancellations) > 1 or "cancelled" not in (reply or "").lower()):
                reply = " ".join(receipt.say for receipt in cancellations)
            if reply is None:
                say, display, events = AGENT_FAILURE_SAY, AGENT_FAILURE_SAY, []
            else:
                say, display, events = self._guard(session_id, runtime, reply, since=heard.created_at)
            runtime.last_say = say
            snapshot = self._snapshot(session_id, say, display, events)
            snapshot["quotes"] = self.turn_quotes(session_id, since=heard.created_at)
            if cancellations:
                snapshot["cancellation_display"] = " ".join(receipt.display for receipt in cancellations)
            return snapshot

    def state(self, session_id: str, voice_key: str) -> dict[str, Any]:
        self._authenticate(session_id, voice_key)
        return self._snapshot(session_id, "", "", [])

    def turn_quotes(self, session_id: str, *, since: str) -> list[dict[str, Any]]:
        """Use the signed search receipt as the source of displayed fares."""
        return [
            {"id": receipt.id, "options": [
                {"title": line.label, "price_paise": line.amount_paise} for line in receipt.lines
            ]}
            for receipt in self._receipts.for_session(session_id)
            if receipt.kind == ReceiptKind.QUOTE and receipt.created_at >= since
            and receipt.display.startswith(("For ", "No ")) and self._receipts.verify(receipt)
        ]

    # ---- internals ----

    def _authenticate(self, session_id: str, voice_key: str) -> _Runtime:
        if not isinstance(session_id, str) or not isinstance(voice_key, str) or not session_id or not voice_key:
            raise VoiceAuthError("session_id and voice_key are required")
        if not self._sessions.exists(session_id) or not self._sessions.verify_voice_key(session_id, voice_key):
            raise VoiceAuthError("unknown session or wrong voice key")
        return self._runtime(session_id)

    def _runtime(self, session_id: str) -> _Runtime:
        runtime = self._runtimes.get(session_id)
        if runtime is None:
            raise VoiceSessionGone("this session was started before the server restarted; start a new one")
        return runtime

    async def _ask_agent(self, session: AgentSession, transcript: str) -> str | None:
        try:
            return await self._agent.respond(session, transcript)
        except Exception:
            # Fail closed: the traveller hears an apology, never half an answer. Logged once, here.
            logger.exception("agent failed for session %s", session.session_id)
            return None

    def _guard(
        self, session_id: str, runtime: _Runtime, reply: str, *, since: str
    ) -> tuple[str, str, list[dict[str, Any]]]:
        """The text to speak and show, plus one checker event per rupee figure in the reply.

        Why `since`: a figure must come from a receipt of this turn's own tool calls, so an amount
        from an earlier turn cannot be recycled into an unrelated sentence.
        """
        if extract_amounts(reply):
            runtime.amount_replies += 1
            if runtime.amount_replies == runtime.plant_turn:
                logger.warning("planting a misquote in reply %d of session %s", runtime.amount_replies, session_id)
                reply = plant_misquote(reply)
        return self._check(session_id, reply, since=since)

    def _check(self, session_id: str, reply: str, *, since: str) -> tuple[str, str, list[dict[str, Any]]]:
        result = check(reply, self._receipts.amounts(session_id, since=since))
        events = [_event(amount, blocked=False) for amount in result.matched]
        events += [_event(amount, blocked=True) for amount in result.unmatched]
        events.sort(key=lambda event: event["position"])
        if result.ok:
            return reply, reply, events
        for amount in result.unmatched:
            logger.warning("blocked unbacked amount %s (%d paise) in session %s", amount.raw, amount.paise, session_id)
        say, display = self._replacement(session_id)
        return say, display, events

    def _replacement(self, session_id: str) -> tuple[str, str]:
        receipts = self._receipts.for_session(session_id)
        if not receipts:
            return CHECK_PREFIX + NO_RECEIPT_SAY, CHECK_PREFIX + NO_RECEIPT_SAY
        latest = receipts[-1]
        return CHECK_PREFIX + latest.say, CHECK_PREFIX + latest.display

    def _snapshot(self, session_id: str, say: str, display: str, events: list[dict[str, Any]]) -> dict[str, Any]:
        itinerary = self._itinerary_view(session_id)  # first: it sweeps expired holds, which changes the balances
        return {
            "say": say,
            "display": display,
            "checker_events": [{k: v for k, v in event.items() if k != "position"} for event in events],
            "balances": self._ledger.balances(session_id),
            "budget": self._ledger.budget(session_id),
            "itinerary": itinerary,
            "receipts": [self._receipt_summary(receipt) for receipt in self._receipts.for_session(session_id)],
        }

    def _receipt_summary(self, receipt: Receipt) -> dict[str, Any]:
        return {
            "id": receipt.id,
            "kind": receipt.kind,
            "signature": receipt.signature,
            "verified": self._receipts.verify(receipt),
        }


def _event(amount: Amount, *, blocked: bool) -> dict[str, Any]:
    return {
        "blocked": blocked,
        "ok": not blocked,
        "raw": amount.raw,
        "paise": amount.paise,
        "position": amount.span[0],  # only for ordering; dropped before the response
    }


def _validated_transcript(transcript: object) -> str:
    if not isinstance(transcript, str) or not transcript.strip():
        raise VoiceInputError("transcript must be a non-empty string")
    text = transcript.strip()
    if len(text) > MAX_TRANSCRIPT_CHARS:
        raise VoiceInputError(f"transcript is longer than {MAX_TRANSCRIPT_CHARS} characters")
    return text


def _validated_plant_turn(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise VoiceInputError("plant_misquote_turn must be a positive integer or null")
    return value
