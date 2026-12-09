"""Live mode: the traveller talks to a Gemini native-audio model that calls this server's MCP tools.

The model speaks before the checker can read what it said, so the guard runs after each model turn:
a figure the receipts do not back is flagged on screen and corrected aloud by the server, using the
latest receipt's own sentence. What the traveller says is recorded as a trusted utterance before
any tool of that turn runs, so a spoken "yes" can confirm a hold and the model cannot invent one.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from google.genai import types as genai_types

from nomad_mcp.constants import Action
from nomad_mcp.voice.agent import AgentSession, ToolboxFactory, _gemini_declaration, _gemini_response_payload
from nomad_mcp.voice.audio import (
    BROWSER_GONE,
    KEY_TEXT,
    KEY_TYPE,
    MIC_AUDIO_MIME,
    PAUSE,
    TYPE_ERROR,
    GeminiTtsAdapter,
    TtsError,
    read_browser,
    send_json,
    stop_task,
    wav_to_pcm,
)
from nomad_mcp.voice.prompts import LIVE_SYSTEM_PROMPT, VOICE_ENDED_SAY, wants_to_end_voice
from nomad_mcp.voice.shell import MAX_TRANSCRIPT_CHARS, VoiceShell

logger = logging.getLogger(__name__)

HEARD_WAIT_S = 2.0  # how long a tool call waits for the traveller's words before it runs without them
HEARD_SETTLE_S = 0.5  # quiet time with no new fragment before the words count as complete
FILLERS = re.compile(r"(?:u+h+m*|u+m+|a+h+|e+h+|e+r+m*|h+m+|m{2,}|अं|हम्म)", re.IGNORECASE)
TOOL_DRAIN_S = 5.0  # how long a reconnect lets running tools finish and answer on the old connection
NO_RECEIPTS_SINCE = "\U0010ffff"  # sorts after every timestamp: a turn with no words on record admits no receipt
RECONNECT_DELAY_S = 0.3
MAX_RECONNECT_FAILURES = 3  # in a row, without a single message in between
CLOSE_REPLACED = 4409

TYPE_HEARD = "heard"
TYPE_SAID = "said"
TYPE_INTERRUPTED = "interrupted"
TYPE_TURN = "turn"
TYPE_CORRECTION = "correction"
ACTION_LABELS = {
    "search_flights": "Checking flight options…",
    "search_stays": "Finding stays for your dates…",
    "search_activities": "Finding things to do…",
    "recommend": "Comparing your options…",
    "hold": "Holding your selection…",
    "commit": "Confirming your booking…",
    "propose_change": "Checking the new fare, fee and refund…",
    "apply_change": "Applying your confirmed change…",
    "reconcile": "Checking your budget against the ledger…",
}
SNAPSHOT_KEYS = ("checker_events", "balances", "budget", "itinerary", "receipts")

MSG_SESSION_ENDED = "The live conversation ended. Press Restart to talk again."
RECOVERY_PROMPT = (
    "The previous Gemini Live connection for this traveller expired. This is still the same Nomad trip session. "
    "Server-side bookings, budget and preferences are authoritative; use the available tools to check current state "
    "before discussing them. Do not treat anything from before the reconnect, or this note, as current consent. "
    "Briefly say that the voice connection recovered and ask what the traveller would like to do next. Do not give "
    "the first-time greeting."
)
RECOVERY_CONTEXT = (
    "The voice connection recovered after a brief interruption. Continue the current trip, do not start a new one. "
    "Briefly tell the traveller you are back and ask how they would like to continue."
)
MSG_CORRECTION_NOT_SPOKEN = "I could not speak that correction aloud; please read it on screen."
TOOL_GATE_ERROR = "The tool could not run because the traveller's words could not be recorded."
TOOL_INTERRUPTED = "The traveller interrupted. Wait for their next turn."
TOOL_FAILED_ERROR = "The tool call failed."
CORRECTION_NOTE = (
    "Server check: the figure you just said was wrong and has been withdrawn. "
    'The traveller was told this instead: "{say}" Do not repeat the wrong figure; '
    "use only the figures in that sentence."
)


class ActiveConnections:
    """At most one live connection per voice session; a newer one replaces the older.

    Why replace rather than refuse: after a dropped network the old socket can linger on the server,
    and the traveller's Restart must not be locked out by their own ghost.
    """

    def __init__(self) -> None:
        self._active: dict[str, Any] = {}

    async def claim(self, session_id: str, browser: Any) -> None:
        previous = self._active.get(session_id)
        self._active[session_id] = browser
        if previous is not None:
            with contextlib.suppress(RuntimeError):  # it may already be closing
                await previous.close(code=CLOSE_REPLACED)

    def release(self, session_id: str, browser: Any) -> None:
        if self._active.get(session_id) is browser:
            del self._active[session_id]


@dataclass
class _Turn:
    """One exchange: what the traveller said, and what the model said back."""

    heard: list[str] = field(default_factory=list)
    said: list[str] = field(default_factory=list)
    recorded: bool = False
    heard_final: bool = False
    heard_arrived: asyncio.Event = field(default_factory=asyncio.Event)
    heard_changed: asyncio.Event = field(default_factory=asyncio.Event)
    since: str | None = None  # when the traveller's words were recorded; receipts must be newer
    budget_ack: str = ""
    cancellations: list[tuple[str, str]] = field(default_factory=list)

    def heard_text(self) -> str:
        return "".join(self.heard).strip()[:MAX_TRANSCRIPT_CHARS]

    def is_filler(self) -> bool:
        words = re.findall(r"[\w\u0900-\u097f]+", self.heard_text())
        return bool(words) and all(FILLERS.fullmatch(word) for word in words)


class LiveBridge:
    def __init__(
        self,
        *,
        shell: VoiceShell,
        client: Any,
        model: str,
        toolbox_factory: ToolboxFactory,
        speaker: GeminiTtsAdapter,
        system_prompt: str = LIVE_SYSTEM_PROMPT,
        heard_wait_s: float = HEARD_WAIT_S,
        heard_settle_s: float = HEARD_SETTLE_S,
        tool_drain_s: float = TOOL_DRAIN_S,
        reconnect_delay_s: float = RECONNECT_DELAY_S,
    ) -> None:
        if None in (shell, client, toolbox_factory, speaker) or not model:
            raise ValueError("shell, client, model, toolbox_factory and speaker are required")
        self.shell = shell
        self.client = client
        self.model = model
        self.toolbox_factory = toolbox_factory
        self.speaker = speaker
        self.system_prompt = system_prompt
        self.heard_wait_s = heard_wait_s
        self.heard_settle_s = heard_settle_s
        self.tool_drain_s = tool_drain_s
        self.reconnect_delay_s = reconnect_delay_s

    async def run(self, browser: Any, session: AgentSession) -> None:
        """Bridge until the browser disconnects or Gemini cannot be resumed. Leaves no task or connection behind."""
        if browser is None or session is None:
            raise ValueError("browser and session are required")
        async with self.toolbox_factory(session.mcp_token) as toolbox:
            tools = await toolbox.list_tools()
            conversation = _Conversation(self, browser, session, toolbox, _live_config(self.system_prompt, tools))
            await conversation.run()


def _live_config(system_prompt: str, tools: list) -> dict[str, Any]:
    # BLOCKING on every declaration: 3.8 defaults to NON_BLOCKING, and a figure must come from a real result.
    declarations = [
        _gemini_declaration(tool).model_copy(update={"behavior": genai_types.Behavior.BLOCKING}).model_dump(mode="json", exclude_none=True)
        for tool in tools
    ]
    config: dict[str, Any] = {
        "response_modalities": ["AUDIO"],
        "output_audio_transcription": {},
        "input_audio_transcription": {
            "language_codes": ["en-IN", "hi-IN"],
            "custom_vocabulary": [
                "Bengaluru", "Dabolim", "Mopa", "Calangute", "Kochi", "IndiGo", "lakh", "crore",
            ],
        },
        "speech_config": {
            "language_code": "en-IN",
            "voice_config": {"prebuilt_voice_config": {"voice_name": "Kore"}},
        },
        "realtime_input_config": {
            "activity_handling": "START_OF_ACTIVITY_INTERRUPTS",
            "automatic_activity_detection": {
                "start_of_speech_sensitivity": "START_SENSITIVITY_HIGH",
                "prefix_padding_ms": 100,
                "end_of_speech_sensitivity": "END_SENSITIVITY_LOW",
                "silence_duration_ms": 1050,
            },
        },
        "system_instruction": system_prompt,
        "context_window_compression": {"sliding_window": {}},
    }
    if declarations:
        config["tools"] = [{"function_declarations": declarations}]
    return config


def _is_expired_resumption_error(error: BaseException) -> bool:
    message = str(error).casefold()
    return "session" in message and ("not found" in message or "expired" in message)


class _Conversation:
    """The state of one browser's live conversation, across Gemini reconnects."""

    def __init__(self, bridge: LiveBridge, browser: Any, session: AgentSession, toolbox: Any, config: dict[str, Any]):
        self._bridge = bridge
        self._browser = browser
        self._session = session
        self._toolbox = toolbox
        self._config = config
        self._audio: asyncio.Queue = asyncio.Queue()
        self._turn = _Turn()
        self._interrupted_turn: _Turn | None = None
        self._resume_handle: str | None = None
        self._greeted = False
        self._recovery_pending = False
        self._tool_tasks: set[asyncio.Task] = set()
        self._got_message = False

    async def run(self) -> None:
        reader = asyncio.create_task(read_browser(self._browser, self._audio))
        try:
            failures = 0
            while not reader.done():
                self._got_message = False
                await self._one_connection()
                if reader.done():
                    return
                failures = 0 if self._got_message else failures + 1
                if self._recovery_pending:
                    if failures >= MAX_RECONNECT_FAILURES:
                        logger.error("fresh live recovery failed for session %s", self._session.session_id)
                        await send_json(self._browser, {KEY_TYPE: TYPE_ERROR, "message": MSG_SESSION_ENDED})
                        return
                    await asyncio.sleep(self._bridge.reconnect_delay_s)
                    continue
                if self._resume_handle is None or failures >= MAX_RECONNECT_FAILURES:
                    logger.error("live conversation for session %s ended and cannot resume", self._session.session_id)
                    await send_json(self._browser, {KEY_TYPE: TYPE_ERROR, "message": MSG_SESSION_ENDED})
                    return
                await asyncio.sleep(self._bridge.reconnect_delay_s)
        finally:
            await stop_task(reader)

    async def _one_connection(self) -> None:
        resume_handle = self._resume_handle
        config = {**self._config, "session_resumption": {"handle": self._resume_handle}}
        if self._recovery_pending:
            config["system_instruction"] = f"{self._config['system_instruction']}\n\n{RECOVERY_PROMPT}"
        try:
            async with self._bridge.client.aio.live.connect(model=self._bridge.model, config=config) as gemini:
                if self._recovery_pending:
                    await gemini.send_client_content(
                        turns=genai_types.Content(role="user", parts=[genai_types.Part(text=RECOVERY_CONTEXT)]),
                        turn_complete=True,
                    )
                    self._recovery_pending = False
                    self._greeted = True
                elif not self._greeted and self._bridge.shell.has_delivery(self._session.session_id):
                    greeting = genai_types.Content(role="user", parts=[genai_types.Part(
                        text="The travel session has started. Greet the traveller as Priya from Nomad and ask where they'd like to go.",
                    )])
                    await gemini.send_client_content(turns=greeting, turn_complete=True)
                    self._greeted = True
                sender = asyncio.create_task(self._pump_audio(gemini))
                receiver = asyncio.create_task(self._pump_messages(gemini))
                try:
                    await asyncio.wait({sender, receiver}, return_when=asyncio.FIRST_COMPLETED)
                    await self._drain_tools()
                finally:
                    for task in (sender, receiver, *self._tool_tasks):
                        await stop_task(task)
                    self._tool_tasks.clear()
                for task in (sender, receiver):
                    if not task.cancelled() and task.exception() is not None:
                        error = task.exception()
                        if resume_handle and _is_expired_resumption_error(error):
                            self._prepare_fresh_recovery()
                        else:
                            logger.error("live task for session %s ended with %r", self._session.session_id, error)
        except Exception as error:
            if resume_handle and _is_expired_resumption_error(error):
                self._prepare_fresh_recovery()
            else:
                logger.exception("live connection for session %s failed", self._session.session_id)

    def _prepare_fresh_recovery(self) -> None:
        """Discard an expired Gemini handle and continue with a fresh model session."""
        self._resume_handle = None
        self._recovery_pending = True
        logger.warning("Gemini resume handle expired for session %s; reconnecting fresh", self._session.session_id)

    async def _drain_tools(self) -> None:
        """Let a running tool (a booking may already be committed) answer on this connection before it closes."""
        if self._tool_tasks:
            await asyncio.wait(set(self._tool_tasks), timeout=self._bridge.tool_drain_s)

    # ---- browser -> Gemini ----

    async def _pump_audio(self, gemini: Any) -> None:
        while True:
            item = await self._audio.get()
            if item is BROWSER_GONE:
                return
            if item is not PAUSE:
                await gemini.send_realtime_input(audio=genai_types.Blob(data=item, mime_type=MIC_AUDIO_MIME))

    # ---- Gemini -> browser ----

    async def _pump_messages(self, gemini: Any) -> None:
        while True:  # receive() returns after each turn_complete; the connection itself lives on
            async for message in gemini.receive():
                self._got_message = True
                if getattr(message, "go_away", None) is not None:
                    return
                await self._handle(gemini, message)

    async def _handle(self, gemini: Any, message: Any) -> None:
        update = getattr(message, "session_resumption_update", None)
        if update is not None and getattr(update, "new_handle", None) and getattr(update, "resumable", True) is not False:
            self._resume_handle = update.new_handle
        calls = getattr(getattr(message, "tool_call", None), "function_calls", None)
        if calls:
            turn = self._turn
            await self._mark_heard_final()
            task = asyncio.create_task(self._answer_tool_calls(gemini, list(calls), turn))
            self._tool_tasks.add(task)
            task.add_done_callback(self._tool_tasks.discard)
        content = getattr(message, "server_content", None)
        if content is None:
            return
        await self._handle_content(gemini, content)

    async def _handle_content(self, gemini: Any, content: Any) -> None:
        if getattr(content, "interrupted", False):
            await self._on_interrupted()
        input_transcription = getattr(content, "input_transcription", None)
        heard = getattr(input_transcription, "text", None)
        if heard:
            await self._on_heard(heard)
        if (
            getattr(input_transcription, "finished", False) and self._interrupted_turn is None
            and self._turn.heard and not self._turn.heard_final and not self._turn.is_filler()
        ):
            await send_json(self._browser, {KEY_TYPE: "thinking"})
        said = getattr(getattr(content, "output_transcription", None), "text", None)
        if self._interrupted_turn is not None:
            # Gemini still completes the cut-off turn. Its final transcript belongs to the
            # checker, while the traveller's new words belong to the next turn.
            if said:
                self._interrupted_turn.said.append(said)
            if getattr(content, "turn_complete", False):
                await self._finish_turn(gemini)
            return

        for part in getattr(getattr(content, "model_turn", None), "parts", None) or []:
            data = getattr(getattr(part, "inline_data", None), "data", None)
            if data and not self._turn.is_filler() and not self._is_delivery_turn(self._turn):
                await self._mark_heard_final()
                await self._browser.send_bytes(data)
        if said:
            await self._on_said(said)
        if getattr(content, "turn_complete", False):
            await self._finish_turn(gemini)

    async def _on_heard(self, text: str) -> None:
        self._turn.heard.append(text)
        self._turn.heard_arrived.set()
        self._turn.heard_changed.set()
        await send_json(self._browser, {KEY_TYPE: TYPE_HEARD, KEY_TEXT: "".join(self._turn.heard), "final": False})

    async def _mark_heard_final(self) -> None:
        """The model has started to answer, so the traveller's turn is over."""
        turn = self._turn
        if turn.heard_final or not turn.heard or turn.is_filler():
            return
        turn.heard_final = True
        await send_json(self._browser, {KEY_TYPE: TYPE_HEARD, KEY_TEXT: "".join(turn.heard), "final": True})

    async def _on_said(self, text: str) -> None:
        if self._turn.is_filler() or self._is_delivery_turn(self._turn):
            return
        await self._mark_heard_final()
        self._turn.said.append(text)
        await send_json(self._browser, {KEY_TYPE: TYPE_SAID, KEY_TEXT: "".join(self._turn.said)})

    async def _on_interrupted(self) -> None:
        if self._interrupted_turn is None:
            self._interrupted_turn, self._turn = self._turn, _Turn()
            self._interrupted_turn.heard_arrived.set()
            self._interrupted_turn.heard_changed.set()
        await send_json(self._browser, {KEY_TYPE: TYPE_INTERRUPTED})

    # ---- the trust gate ----

    def _is_delivery_turn(self, turn: _Turn) -> bool:
        return self._bridge.shell.handles_delivery(self._session.session_id, turn.heard_text())

    def _record_heard_once(self, turn: _Turn) -> None:
        """Record this traveller turn as a trusted utterance, exactly once. No await: nothing can interleave."""
        text = turn.heard_text()
        if turn.recorded or not text or turn.is_filler():
            return
        turn.recorded = True
        turn.since = self._bridge.shell.record_heard(self._session.session_id, text)

    async def _answer_tool_calls(self, gemini: Any, calls: list[Any], turn: _Turn) -> None:
        try:
            responses = await self._tool_responses(calls, turn)
            await gemini.send_tool_response(function_responses=responses)
        except Exception:
            logger.exception("answering tool calls failed for session %s", self._session.session_id)

    async def _tool_responses(self, calls: list[Any], turn: _Turn) -> list[genai_types.FunctionResponse]:
        try:
            await self._wait_for_heard(turn)
            if turn is not self._turn:
                return [_function_response(call, {"error": TOOL_INTERRUPTED}) for call in calls]
            if turn.is_filler():
                return [_function_response(call, {"error": "Wait for the traveller to finish speaking."}) for call in calls]
            if wants_to_end_voice(turn.heard_text()):
                return [_function_response(call, {"error": "The traveller ended the voice session."}) for call in calls]
            if self._is_delivery_turn(turn):
                return [_function_response(call, {"error": "The app handles itinerary email. Do not speak."}) for call in calls]
            self._record_heard_once(turn)
        except Exception:
            # Fail closed: without the traveller's words on record no tool may run, or a confirmation could be invented.
            logger.exception("could not record the traveller's words for session %s", self._session.session_id)
            return [_function_response(call, {"error": TOOL_GATE_ERROR}) for call in calls]
        responses = []
        for call in calls:
            if turn is self._turn:
                responses.append(await self._run_tool(call, turn))
            else:
                responses.append(_function_response(call, {"error": TOOL_INTERRUPTED}))
        return responses

    async def _wait_for_heard(self, turn: _Turn) -> None:
        if turn.recorded:
            return
        if not turn.heard:
            with contextlib.suppress(TimeoutError):  # the model may call a tool with no speech to record
                await asyncio.wait_for(turn.heard_arrived.wait(), self._bridge.heard_wait_s)
        # Transcription arrives in fragments: recording "yes" before "...actually no" would confirm a hold.
        while turn is self._turn and turn.heard:
            turn.heard_changed.clear()
            try:
                settle = self._bridge.heard_wait_s if turn.is_filler() else self._bridge.heard_settle_s
                await asyncio.wait_for(turn.heard_changed.wait(), settle)
            except TimeoutError:
                return

    async def _run_tool(self, call: Any, turn: _Turn) -> genai_types.FunctionResponse:
        try:
            action = ACTION_LABELS.get(call.name)
            if action and self._bridge.shell.has_delivery(self._session.session_id):
                await send_json(self._browser, {KEY_TYPE: "action", KEY_TEXT: action})
            outcome = await self._toolbox.call(call.name, dict(call.args or {}))
        except Exception:
            logger.exception("tool %s failed for session %s", call.name, self._session.session_id)
            return _function_response(call, {"error": TOOL_FAILED_ERROR})
        payload = _gemini_response_payload(outcome)
        if call.name == "update_profile" and payload.get("ok") and "Your budget is now" in payload.get("say", ""):
            turn.budget_ack = payload["say"].split(". ")[0].rstrip(".") + "."
        if call.name == "apply_change" and payload.get("ok") and payload.get("action") in (Action.CANCEL, Action.CANCEL_NIGHTS):
            say, display = payload.get("say"), payload.get("display")
            if isinstance(say, str) and say and isinstance(display, str):
                turn.cancellations.append((say, display))
        return _function_response(call, payload)

    # ---- the checker, after the model has spoken ----

    async def _finish_turn(self, gemini: Any) -> None:
        turn = self._interrupted_turn
        interrupted = turn is not None
        if turn is None:
            await self._mark_heard_final()
            turn, self._turn = self._turn, _Turn()
        else:
            self._interrupted_turn = None
        if turn.is_filler():
            return
        try:
            self._record_heard_once(turn)
        except Exception:
            logger.exception("could not record the traveller's words for session %s", self._session.session_id)
        said = "" if self._is_delivery_turn(turn) else "".join(turn.said).strip()
        since = turn.since if turn.since is not None else NO_RECEIPTS_SINCE
        snapshot = self._bridge.shell.guard_spoken(self._session.session_id, said, since=since)
        message = {
            KEY_TYPE: TYPE_TURN,
            "display": said,
            "checked_display": snapshot["display"],
            "heard": turn.heard_text(),
            "quotes": self._bridge.shell.turn_quotes(self._session.session_id, since=since),
            **{key: snapshot[key] for key in SNAPSHOT_KEYS},
        }
        if turn.cancellations:
            message["cancellation_display"] = " ".join(display for _, display in turn.cancellations)
        await send_json(self._browser, message)
        if any(event["blocked"] for event in snapshot["checker_events"]):
            if interrupted:
                await send_json(self._browser, {KEY_TYPE: TYPE_CORRECTION, "display": snapshot["display"]})
            else:
                await self._correct(gemini, snapshot["say"], snapshot["display"])
        if not interrupted:
            if wants_to_end_voice(turn.heard_text()):
                await send_json(self._browser, {KEY_TYPE: "end_voice", KEY_TEXT: VOICE_ENDED_SAY})
                return
            if turn.budget_ack and "budget" not in said.lower():
                await send_json(self._browser, {KEY_TYPE: "budget_ack", KEY_TEXT: turn.budget_ack})
            if turn.cancellations and (len(turn.cancellations) > 1 or not re.search(r"\bcancell?ed\b", said, re.IGNORECASE)):
                cancellation = " ".join(say for say, _ in turn.cancellations)
                await send_json(self._browser, {KEY_TYPE: "cancellation_speech", KEY_TEXT: cancellation})
            delivery = await self._bridge.shell.delivery_reply(self._session.session_id, turn.heard_text())
            if delivery:
                await send_json(self._browser, {KEY_TYPE: "delivery", "text": delivery})

    async def _correct(self, gemini: Any, say: str, display: str) -> None:
        await send_json(self._browser, {KEY_TYPE: TYPE_CORRECTION, "display": display})
        note = genai_types.Content(role="user", parts=[genai_types.Part(text=CORRECTION_NOTE.format(say=say))])
        try:
            await gemini.send_client_content(turns=note, turn_complete=False)
        except Exception:
            logger.exception("could not tell the model about the correction for session %s", self._session.session_id)


def _function_response(call: Any, payload: dict[str, Any]) -> genai_types.FunctionResponse:
    return genai_types.FunctionResponse(id=call.id, name=call.name, response=payload)
