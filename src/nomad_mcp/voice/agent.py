"""The untrusted agent: turns the traveller's words into MCP tool calls and a spoken reply.

Every implementation talks to the server only as an MCP client over streamable HTTP, with the
session's bearer token. None of them can write an utterance or sign a receipt, and none computes
money: amounts reach the traveller only through a tool's `say`, which the trusted shell re-checks.

Three agents share one `Agent` protocol:
  * GeminiAgent / OpenAICompatAgent: an LLM backend (Strategy) driven by the shared `LlmAgent` loop.
  * RulesAgent: a deterministic intent parser for the finale phrases, so the demo needs no key.
An LLM agent is wrapped in a `FallbackAgent`: when its provider fails (bad key, retired model, quota)
the rules agent answers that turn and the traveller is told, instead of hearing a generic apology.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Protocol

import httpx
from google import genai
from google.genai import errors as genai_errors
from google.genai import types as genai_types
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client
from mcp.shared.exceptions import MCPError
from mcp_types import TextContent

from nomad_mcp.config import Settings, traveller_today
from nomad_mcp.constants import AgentName, ErrorCode
from nomad_mcp.suppliers.base import next_friday
from nomad_mcp.voice import prompts

logger = logging.getLogger(__name__)

MAX_TOOL_CALLS = 8
RATE_LIMIT_ATTEMPTS = 4
RATE_LIMIT_BASE_DELAY_SECONDS = 1.0
# A provider that asks for a longer wait than this is not worth waiting for in a live conversation.
MAX_RETRY_WAIT_SECONDS = 15.0
HTTP_RATE_LIMITED = 429
# Gemini answers these when the model is momentarily overloaded; a retry usually succeeds.
GEMINI_TRANSIENT_CODES = frozenset({500, 503})
OPENAI_TIMEOUT_SECONDS = 60.0
MCP_PATH = "/mcp"


class ToolName:
    """The twelve MCP tools the rules agent calls (names are fixed by SPEC section 3)."""

    SEARCH_FLIGHTS = "search_flights"
    RECOMMEND = "recommend"
    SEARCH_STAYS = "search_stays"
    SEARCH_ACTIVITIES = "search_activities"
    UPDATE_PROFILE = "update_profile"
    GET_ITINERARY = "get_itinerary"
    HOLD = "hold"
    COMMIT = "commit"
    PROPOSE_CHANGE = "propose_change"
    APPLY_CHANGE = "apply_change"
    RECONCILE = "reconcile"


class AgentError(RuntimeError):
    """The agent could not produce a reply; the shell tells the traveller and logs it."""


class RateLimitedError(AgentError):
    """The model provider answered 429."""


# ---------------------------------------------------------------------------------------------
# What every agent shares
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class AgentSession:
    session_id: str
    mcp_token: str


class Agent(Protocol):
    async def respond(self, session: AgentSession, transcript: str) -> str:
        """The text to speak for one traveller utterance. May raise AgentError."""
        ...


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass(frozen=True)
class ToolOutcome:
    text: str
    is_error: bool
    data: Any = None  # the parsed JSON object when the tool returned one


class Toolbox(Protocol):
    async def list_tools(self) -> list[ToolSpec]: ...

    async def call(self, name: str, arguments: dict[str, Any]) -> ToolOutcome: ...


ToolboxFactory = Callable[[str], AbstractAsyncContextManager[Toolbox]]
"""Opens a Toolbox for one session's bearer token."""


class McpToolbox:
    """A connected MCP client seen as a list of tools and a way to call them."""

    def __init__(self, client: Client) -> None:
        if client is None:
            raise ValueError("client is required")
        self._client = client

    async def list_tools(self) -> list[ToolSpec]:
        result = await self._client.list_tools()
        return [ToolSpec(tool.name, tool.description or "", dict(tool.input_schema)) for tool in result.tools]

    async def call(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        if not name:
            raise ValueError("tool name is required")
        try:
            result = await self._client.call_tool(name, arguments)
        except MCPError as error:
            # A rejected call (unknown tool, bad arguments) is something the agent can recover from.
            return ToolOutcome(text=str(error), is_error=True)
        text = "\n".join(block.text for block in result.content if isinstance(block, TextContent))
        data = result.structured_content or _parse_json_object(text)
        return ToolOutcome(text=text or json.dumps(data), is_error=bool(result.is_error), data=data)


def http_toolbox_factory(mcp_url: str | Callable[[], str]) -> ToolboxFactory:
    """A factory that connects to the server's /mcp endpoint with the session's bearer token.

    `mcp_url` may be a function, for a URL only known once the server is listening.
    """
    if not mcp_url:
        raise ValueError("mcp_url is required")

    @asynccontextmanager
    async def connect(mcp_token: str) -> AsyncIterator[Toolbox]:
        if not mcp_token:
            raise ValueError("mcp_token is required")
        url = mcp_url() if callable(mcp_url) else mcp_url
        http = create_mcp_http_client(headers={"Authorization": f"Bearer {mcp_token}"})
        async with http, Client(streamable_http_client(url, http_client=http)) as client:
            yield McpToolbox(client)

    return connect


def _parse_json_object(text: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


async def with_backoff(
    call: Callable[[], Awaitable[Any]],
    *,
    is_rate_limited: Callable[[Exception], bool],
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    retry_delay: Callable[[Exception], float | None] = lambda error: None,
) -> Any:
    """Run `call`, retrying while the provider says 429 (free tiers do).

    The provider's own `retry_delay` is honoured when it gives one; otherwise delays double. A wait
    longer than MAX_RETRY_WAIT_SECONDS is refused: the error is raised so the caller can fall back.
    """
    delay = RATE_LIMIT_BASE_DELAY_SECONDS
    for attempt in range(1, RATE_LIMIT_ATTEMPTS + 1):
        try:
            return await call()
        except Exception as error:
            if not is_rate_limited(error) or attempt == RATE_LIMIT_ATTEMPTS:
                raise
            suggested = retry_delay(error)
            wait = delay if suggested is None else suggested
            if wait > MAX_RETRY_WAIT_SECONDS:
                raise
            logger.warning("model rate limited (attempt %d of %d); retrying in %.1fs", attempt, RATE_LIMIT_ATTEMPTS, wait)
            await sleep(wait)
            delay *= 2
    raise AssertionError("unreachable: the last attempt returns or raises")


# ---------------------------------------------------------------------------------------------
# LLM agents: one loop, two interchangeable backends
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ModelTurn:
    text: str
    tool_calls: tuple[ToolCall, ...] = ()


class LlmBackend(Protocol):
    """One model provider. It owns its own history format; the loop only passes the list around."""

    def add_user_message(self, history: list, text: str) -> None: ...

    async def generate(self, history: list, tools: Sequence[ToolSpec]) -> ModelTurn:
        """Ask the model for its next move and record that move in `history`."""
        ...

    def add_tool_results(self, history: list, results: Sequence[tuple[ToolCall, ToolOutcome]]) -> None: ...


class LlmAgent:
    """Runs the manual tool loop (at most MAX_TOOL_CALLS calls per utterance) on any LlmBackend."""

    def __init__(
        self, backend: LlmBackend, toolbox_factory: ToolboxFactory, *, max_tool_calls: int = MAX_TOOL_CALLS
    ) -> None:
        if backend is None or toolbox_factory is None:
            raise ValueError("backend and toolbox_factory are required")
        if max_tool_calls <= 0:
            raise ValueError("max_tool_calls must be positive")
        self._backend = backend
        self._toolbox_factory = toolbox_factory
        self._max_tool_calls = max_tool_calls
        self._histories: dict[str, list] = {}

    async def respond(self, session: AgentSession, transcript: str) -> str:
        _require_text(transcript, "transcript")
        history = self._histories.setdefault(session.session_id, [])
        checkpoint = len(history)
        try:
            self._backend.add_user_message(history, transcript)
            return await self._run_turn(session, history)
        except BaseException:
            # A half-finished turn would leave a tool call without its result, which providers reject.
            del history[checkpoint:]
            raise

    async def _run_turn(self, session: AgentSession, history: list) -> str:
        async with self._toolbox_factory(session.mcp_token) as toolbox:
            tools = await toolbox.list_tools()
            calls_made = 0
            while True:
                turn = await self._backend.generate(history, tools)
                if not turn.tool_calls:
                    if not turn.text.strip():
                        raise AgentError("the model returned neither text nor a tool call")
                    return turn.text.strip()
                calls_made += len(turn.tool_calls)
                if calls_made > self._max_tool_calls:
                    raise AgentError(f"the model asked for more than {self._max_tool_calls} tool calls in one turn")
                results = []
                for call in turn.tool_calls:
                    results.append((call, await toolbox.call(call.name, call.arguments)))
                self._backend.add_tool_results(history, results)


class GeminiBackend:
    """Google Gemini through the google-genai SDK, with function declarations from MCP schemas."""

    def __init__(
        self,
        client: genai.Client,
        model: str,
        *,
        system_prompt: str = prompts.SYSTEM_PROMPT,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if client is None or not model:
            raise ValueError("client and model are required")
        self._client = client
        self._model = model
        self._system_prompt = system_prompt
        self._sleep = sleep

    def add_user_message(self, history: list, text: str) -> None:
        history.append(genai_types.Content(role="user", parts=[genai_types.Part(text=text)]))

    async def generate(self, history: list, tools: Sequence[ToolSpec]) -> ModelTurn:
        config = genai_types.GenerateContentConfig(
            system_instruction=self._system_prompt,
            tools=[genai_types.Tool(function_declarations=[_gemini_declaration(tool) for tool in tools])] if tools else None,
            automatic_function_calling=genai_types.AutomaticFunctionCallingConfig(disable=True),
            temperature=0,
        )
        response = await with_backoff(
            lambda: self._client.aio.models.generate_content(model=self._model, contents=history, config=config),
            is_rate_limited=_gemini_retryable,
            sleep=self._sleep,
            retry_delay=_gemini_retry_delay,
        )
        candidates = response.candidates or []
        content = candidates[0].content if candidates else None
        if content is None or not content.parts:
            reason = candidates[0].finish_reason if candidates else "no candidates"
            raise AgentError(f"Gemini returned no content ({reason})")
        history.append(content)  # whole content object: Gemini needs its thought signatures echoed back
        calls = tuple(
            ToolCall(part.function_call.id or part.function_call.name, part.function_call.name, dict(part.function_call.args or {}))
            for part in content.parts
            if part.function_call
        )
        text = "".join(part.text for part in content.parts if part.text and not part.thought)
        return ModelTurn(text=text, tool_calls=calls)

    def add_tool_results(self, history: list, results: Sequence[tuple[ToolCall, ToolOutcome]]) -> None:
        parts = [
            genai_types.Part.from_function_response(name=call.name, response=_gemini_response_payload(outcome))
            for call, outcome in results
        ]
        history.append(genai_types.Content(role="user", parts=parts))


def _gemini_declaration(tool: ToolSpec) -> genai_types.FunctionDeclaration:
    # The raw JSON schema survives intact (anyOf, defaults) only through parameters_json_schema.
    return genai_types.FunctionDeclaration(
        name=tool.name, description=tool.description, parameters_json_schema=tool.input_schema
    )


def _gemini_rate_limited(error: Exception) -> bool:
    return isinstance(error, genai_errors.APIError) and error.code == HTTP_RATE_LIMITED


def _gemini_retryable(error: Exception) -> bool:
    return _gemini_rate_limited(error) or (
        isinstance(error, genai_errors.APIError) and error.code in GEMINI_TRANSIENT_CODES
    )


def _gemini_retry_delay(error: Exception) -> float | None:
    """Seconds Gemini asks us to wait (RetryInfo.retryDelay, e.g. "12s"), or None if it says nothing."""
    body = getattr(error, "details", None)
    entries = (body.get("error") or {}).get("details") if isinstance(body, dict) else None
    for entry in entries or []:
        raw = entry.get("retryDelay") if isinstance(entry, dict) else None
        if isinstance(raw, str) and raw.endswith("s"):
            try:
                return float(raw[:-1])
            except ValueError:
                return None
    return None


def _gemini_response_payload(outcome: ToolOutcome) -> dict[str, Any]:
    if outcome.is_error:
        return {"error": outcome.text}
    return outcome.data if isinstance(outcome.data, dict) else {"result": outcome.text}


class OpenAICompatBackend:
    """Any OpenAI-style /chat/completions endpoint: Groq, Ollama, and friends."""

    def __init__(
        self,
        base_url: str,
        model: str,
        *,
        api_key: str | None = None,
        http: httpx.AsyncClient | None = None,
        system_prompt: str = prompts.SYSTEM_PROMPT,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if not base_url or not model:
            raise ValueError("base_url and model are required")
        self._url = f"{base_url.rstrip('/')}/chat/completions"
        self._model = model
        self._headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._http = http or httpx.AsyncClient(timeout=OPENAI_TIMEOUT_SECONDS)
        self._system_prompt = system_prompt
        self._sleep = sleep

    def add_user_message(self, history: list, text: str) -> None:
        history.append({"role": "user", "content": text})

    async def generate(self, history: list, tools: Sequence[ToolSpec]) -> ModelTurn:
        payload: dict[str, Any] = {
            "model": self._model,
            "messages": [{"role": "system", "content": self._system_prompt}, *history],
            "temperature": 0,
        }
        if tools:
            payload["tools"] = [_openai_tool(tool) for tool in tools]
        body = await with_backoff(
            lambda: self._post(payload),
            is_rate_limited=lambda error: isinstance(error, RateLimitedError),
            sleep=self._sleep,
        )
        try:
            message = body["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as error:
            raise AgentError("the model endpoint answered in an unexpected shape") from error
        calls = tuple(_openai_call(raw, position) for position, raw in enumerate(message.get("tool_calls") or []))
        text = message.get("content") or ""
        history.append(_openai_assistant_message(text, calls))
        return ModelTurn(text=text, tool_calls=calls)

    def add_tool_results(self, history: list, results: Sequence[tuple[ToolCall, ToolOutcome]]) -> None:
        for call, outcome in results:
            history.append({"role": "tool", "tool_call_id": call.id, "content": outcome.text})

    async def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        response = await self._http.post(self._url, json=payload, headers=self._headers)
        if response.status_code == HTTP_RATE_LIMITED:
            raise RateLimitedError("the model endpoint is rate limited")
        if response.status_code >= 400:
            raise AgentError(f"the model endpoint returned HTTP {response.status_code}: {response.text[:200]}")
        return response.json()


def _openai_tool(tool: ToolSpec) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {"name": tool.name, "description": tool.description, "parameters": tool.input_schema},
    }


def _openai_call(raw: dict[str, Any], position: int) -> ToolCall:
    function = raw.get("function") or {}
    arguments = function.get("arguments") or "{}"
    try:
        parsed = json.loads(arguments) if isinstance(arguments, str) else arguments
    except ValueError as error:
        raise AgentError(f"the model sent unreadable arguments for {function.get('name')!r}") from error
    if not isinstance(parsed, dict) or not function.get("name"):
        raise AgentError("the model sent a malformed tool call")
    # Ollama omits call ids; a stable local id keeps the tool result paired with its call.
    return ToolCall(raw.get("id") or f"call_{position}", function["name"], parsed)


def _openai_assistant_message(text: str, calls: Sequence[ToolCall]) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": text or None}
    if calls:
        message["tool_calls"] = [
            {"id": call.id, "type": "function", "function": {"name": call.name, "arguments": json.dumps(call.arguments)}}
            for call in calls
        ]
    return message


# ---------------------------------------------------------------------------------------------
# Rules agent: no model, no key
# ---------------------------------------------------------------------------------------------

_ONES = {
    word: value
    for value, word in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
        "fifteen sixteen seventeen eighteen nineteen".split()
    )
}
_TENS = {word: (value + 2) * 10 for value, word in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split())}
_SCALES = {"thousand": 1_000, "lakh": 100_000, "lac": 100_000, "crore": 10_000_000}
_DIGIT_AMOUNT = re.compile(r"(\d+(?:,\d+)*(?:\.\d+)?)\s*(lakhs?|lacs?|crores?|thousand|k)?\b", re.IGNORECASE)
_SCALE_ALIASES = {"k": 1_000, "lakhs": 100_000, "lacs": 100_000, "crores": 10_000_000, **_SCALES}
_WORD = re.compile(r"[a-z]+")
_CLOCK_DIGITS = re.compile(r"\b(\d{1,2})[:.](\d{2})\b")
_CLOCK_WORDS = re.compile(
    r"\b(one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\s+(?:oh\s+)?"
    r"(twenty[- ]five|thirty[- ]five|forty[- ]five|fifty[- ]five|fifteen|twenty|thirty|forty|fifty|five|ten)\b",
    re.IGNORECASE,
)
_MINUTES_PER_HOUR = 60
_INACTIVE_STATUSES = frozenset({"cancelled", "supplier_cancelled"})
_OPTION_PREFIXES = ("flight:", "stay:", "activity:")
_NON_TEXT_KEYS = frozenset({"id", "option_id", "kind", "supplier", "city", "start", "end", "start_tz", "end_tz", "status"})
_FLIGHT, _STAY, _ACTIVITY = "flight", "stay", "activity"


def parse_rupees(text: str) -> int | None:
    """Whole rupees from "50000", "50,000", "50k", "1.5 lakh" or "fifty thousand"; None if absent."""
    digits = _DIGIT_AMOUNT.search(text)
    if digits:
        scale = _SCALE_ALIASES.get((digits.group(2) or "").lower(), 1)
        return int(Decimal(digits.group(1).replace(",", "")) * scale)
    return _words_to_rupees(_WORD.findall(text.lower().replace("-", " ")))


def _words_to_rupees(words: list[str]) -> int | None:
    total = group = 0
    started = False
    for word in words:
        if word in _ONES or word in _TENS:
            group += _ONES.get(word, 0) + _TENS.get(word, 0)
        elif word == "hundred" and started:
            group *= 100
        elif word == "hundred":
            group = 100
        elif word in _SCALES:
            total += (group or 1) * _SCALES[word]
            group = 0
        elif word == "and" and started:
            continue
        elif started:
            break
        else:
            continue
        started = True
    return total + group if started else None


def clock_time(text: str) -> tuple[int, int] | None:
    """A departure time spoken as "7:10" or "seven ten", as (hour % 12, minute)."""
    digits = _CLOCK_DIGITS.search(text)
    if digits:
        return int(digits.group(1)) % 12, int(digits.group(2))
    words = _CLOCK_WORDS.search(text)
    if words:
        minute_words = words.group(2).lower().replace("-", " ").split()
        minutes = sum(_ONES.get(w, 0) + _TENS.get(w, 0) for w in minute_words)
        return _ONES[words.group(1).lower()] % 12, minutes
    return None


def resolve_weekday(name: str, *, after: date, inclusive: bool = False) -> date:
    """The first date with weekday `name` after `after` (or on it when `inclusive`)."""
    delta = (prompts.WEEKDAYS.index(name) - after.weekday()) % 7
    if delta == 0 and not inclusive:
        delta = 7
    return after + timedelta(days=delta)


def _weekdays_in(text: str) -> list[str]:
    return [word for word in _WORD.findall(text.lower()) if word in prompts.WEEKDAYS]


def _cities_in(text: str) -> list[str]:
    found = [(m.start(), m.group(0)) for m in re.finditer("|".join(prompts.KNOWN_CITIES), text, re.IGNORECASE)]
    return [city for _, city in sorted(found)]


def _content_words(text: str) -> set[str]:
    # City names are dropped so "a hotel in Goa" cannot pick a flight just because it lands in Goa.
    ignored = prompts.GENERIC_WORDS.union(prompts.KNOWN_CITIES)
    return {w for w in _WORD.findall(text.lower()) if len(w) >= 3 and w not in ignored}


def _string_values(item: Any) -> list[str]:
    """Human-readable strings of an option or booking (title, airline, area), ignoring ids and dates."""
    if isinstance(item, str):
        return [item]
    if isinstance(item, dict):
        return [s for key, value in item.items() if key not in _NON_TEXT_KEYS for s in _string_values(value)]
    if isinstance(item, list):
        return [s for value in item for s in _string_values(value)]
    return []


def _item_clock(item: dict) -> tuple[int, int] | None:
    start = item.get("start") or (item.get("option") or {}).get("start") or ""
    match = re.search(r"T(\d{2}):(\d{2})", str(start))
    return (int(match.group(1)) % 12, int(match.group(2))) if match else None


def pick_best(items: Sequence[dict], utterance: str) -> dict | None:
    """The item the traveller named: most shared name words, plus a bonus for a matching clock time."""
    spoken_words, spoken_clock = _content_words(utterance), clock_time(utterance)
    best, best_score = None, 0
    for item in items:
        score = len(spoken_words & _content_words(" ".join(_string_values(item))))
        if spoken_clock is not None and spoken_clock == _item_clock(item):
            score += 3
        if score > best_score:
            best, best_score = item, score
    return best


def find_options(data: Any) -> list[dict]:
    """Every option-shaped dict (its id starts with flight:, stay: or activity:) in a tool result."""
    found: dict[str, dict] = {}

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            option_id = node.get("id") or node.get("option_id")
            if isinstance(option_id, str) and option_id.startswith(_OPTION_PREFIXES):
                found.setdefault(option_id, {**node, "id": option_id})
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(data)
    return list(found.values())


def find_bookings(data: Any) -> list[dict]:
    """The live bookings in a get_itinerary result, each with a normalised `id` and `kind`."""
    bookings: list[dict] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "bookings" and isinstance(value, list):
                    bookings.extend(_normalise_booking(entry) for entry in value if isinstance(entry, dict))
                else:
                    walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(data)
    return [b for b in bookings if b.get("id") and b.get("status") not in _INACTIVE_STATUSES]


def _normalise_booking(entry: dict) -> dict:
    option_id = str(entry.get("option_id") or "")
    kind = entry.get("kind") or (option_id.split(":", 1)[0] if option_id else None)
    return {**entry, "id": entry.get("booking_id") or entry.get("id"), "kind": kind}


def _say_of(outcome: ToolOutcome) -> str:
    if isinstance(outcome.data, dict):
        return str(outcome.data.get("say") or outcome.data.get("display") or prompts.RULES_TOOL_FAILED_SAY)
    return outcome.text or prompts.RULES_TOOL_FAILED_SAY


def _succeeded(outcome: ToolOutcome) -> bool:
    return not outcome.is_error and isinstance(outcome.data, dict) and outcome.data.get("ok") is True


def _error_code(outcome: ToolOutcome) -> str | None:
    return outcome.data.get("error") if isinstance(outcome.data, dict) else None


def _new_key() -> str:
    return uuid.uuid4().hex


@dataclass
class _Trip:
    origin: str
    destination: str
    start: date
    end: date


@dataclass
class _Pending:
    """A hold or proposed change waiting for the traveller's spoken yes."""

    tool: str
    id_arg: str
    id: str
    token: str
    confirm_phrase: str
    idempotency_key: str = field(default_factory=_new_key)  # reused if the same action is retried


@dataclass
class _RulesState:
    trip: _Trip | None = None
    pending: list[_Pending] = field(default_factory=list)
    awaiting_budget: bool = False


class RulesAgent:
    """Understands the finale phrases with regexes and relays each tool's `say` verbatim."""

    def __init__(self, toolbox_factory: ToolboxFactory, *, today: Callable[[], date] = traveller_today) -> None:
        if toolbox_factory is None:
            raise ValueError("toolbox_factory is required")
        self._toolbox_factory = toolbox_factory
        self._today = today
        self._states: dict[str, _RulesState] = {}

    async def respond(self, session: AgentSession, transcript: str) -> str:
        _require_text(transcript, "transcript")
        state = self._states.setdefault(session.session_id, _RulesState())
        async with self._toolbox_factory(session.mcp_token) as toolbox:
            return await _RulesTurn(toolbox, state, self._today()).handle(transcript.strip())


class _RulesTurn:
    """One utterance, handled against a connected toolbox."""

    def __init__(self, toolbox: Toolbox, state: _RulesState, today: date) -> None:
        self._toolbox = toolbox
        self._state = state
        self._today = today
        self._intents: tuple[tuple[re.Pattern[str], Callable[[str], Awaitable[str]]], ...] = (
            (prompts.RECONCILE, self._reconcile),
            (prompts.SUGGEST, self._suggest),
            (prompts.BEACH_FACING, self._beach_facing),
            (prompts.MOVE_FLIGHT, self._move_flight),
            (prompts.DROP, self._drop),
            (prompts.PLAN, self._plan),
            (prompts.BOOK, self._book),
        )

    async def handle(self, text: str) -> str:
        pending = self._state.pending
        if pending and prompts.NEGATIVE.search(text):
            return self._decline()
        if pending and prompts.AFFIRMATIVE.search(text):
            return await self._confirm(text)
        for pattern, handler in self._intents:
            if pattern.search(text):
                return await handler(text)
        if self._state.awaiting_budget and not pending and self._state.trip:
            amount = re.sub(r"^(?:about|around|roughly)\s+|\s*(?:rupees?|inr)$", "", text.lower().strip(" .?!"))
            if _DIGIT_AMOUNT.fullmatch(amount.removeprefix("₹")) or all(
                word in _ONES or word in _TENS or word in _SCALES or word in {"hundred", "and"}
                for word in amount.replace("-", " ").split()
            ):
                budget = parse_rupees(amount)
                if budget:
                    return await self._continue_plan(budget, self._state.trip)
        if pending:
            return f"{prompts.RULES_STILL_WAITING_SAY} {pending[0].confirm_phrase}".strip()
        return prompts.RULES_HELP_SAY

    # ---- confirmation ----

    def _decline(self) -> str:
        self._state.pending.clear()
        return prompts.RULES_DECLINED_SAY

    async def _confirm(self, text: str) -> str:
        pending = self._state.pending[0]
        outcome = await self._call(
            pending.tool,
            {
                pending.id_arg: pending.id,
                "token": pending.token,
                "confirmation_text": text,
                "idempotency_key": pending.idempotency_key,
            },
        )
        if _succeeded(outcome):
            self._state.pending.pop(0)
            return self._join_follow_ups(outcome)
        code = _error_code(outcome)
        if code == ErrorCode.CONFIRMATION_REQUIRED:
            return _say_of(outcome)  # keep the pending action and its key; the traveller can answer again
        self._state.pending.pop(0)
        replacement = self._pending_from(pending.tool, pending.id_arg, outcome)
        if code == ErrorCode.PRICE_CHANGED and replacement is not None:
            self._state.pending.insert(0, replacement)
        return _say_of(outcome)

    def _join_follow_ups(self, outcome: ToolOutcome) -> str:
        said = _say_of(outcome)
        parts = [said]
        for follow_up in outcome.data.get("follow_ups") or []:
            queued = self._pending_from(ToolName.APPLY_CHANGE, "change_id", ToolOutcome("", False, follow_up))
            if queued is None:
                continue
            self._state.pending.append(queued)
            follow_say = str(follow_up.get("say") or "")
            if follow_say and follow_say not in said:
                parts.append(follow_say)
        return " ".join(parts)

    def _pending_from(self, tool: str, id_arg: str, outcome: ToolOutcome) -> _Pending | None:
        data = outcome.data if isinstance(outcome.data, dict) else {}
        identifier, token = data.get(id_arg), data.get("token")
        if not identifier or not token:
            return None
        return _Pending(tool, id_arg, str(identifier), str(token), str(data.get("confirm_phrase") or ""))

    # ---- intents ----

    async def _reconcile(self, _text: str) -> str:
        return _say_of(await self._call(ToolName.RECONCILE, {}))

    async def _suggest(self, text: str) -> str:
        flights = await self._booked_flights()
        trip = self._state.trip or (self._trip_from_flight(flights[0]) if flights else None)
        if trip is None:
            return prompts.RULES_NEED_TRIP_SAY
        arrivals = [day for booking in flights if (day := self._date_of(booking)) is not None]
        start = min(arrivals, default=trip.start)
        end = max(trip.end, start + timedelta(days=1))
        dates = _Trip(trip.origin, trip.destination, start, end)
        activity_day = min(max(self._activity_day(text, dates), start), end - timedelta(days=1))
        lowered = text.lower()
        replies = []
        if self._asked_for(_STAY, lowered):
            replies.append(await self._suggest_option(ToolName.SEARCH_STAYS, self._stay_search(text, dates), text))
        if self._asked_for(_ACTIVITY, lowered) or "activities" in lowered or "things to do" in lowered:
            arguments = {"city": trip.destination, "date_from": activity_day.isoformat(), "date_to": activity_day.isoformat()}
            replies.append(await self._suggest_option(ToolName.SEARCH_ACTIVITIES, arguments, text))
        return " ".join(replies) or prompts.RULES_HELP_SAY

    async def _suggest_option(self, tool: str, arguments: dict[str, Any], wants: str) -> str:
        search = await self._call(tool, arguments)
        ids = [option["id"] for option in find_options(search.data)] if _succeeded(search) else []
        if not ids:
            return _say_of(search)
        return _say_of(await self._call(ToolName.RECOMMEND, {"option_ids": ids, "wants": wants}))

    async def _plan(self, text: str) -> str:
        budget_clause = prompts.BUDGET_CLAUSE.search(text)
        budget = parse_rupees(budget_clause.group("amount")) if budget_clause else None
        origin, destination = self._route(text)
        if destination is None:
            if budget and self._state.trip:
                if self._state.awaiting_budget:
                    return await self._continue_plan(budget, self._state.trip)
                return _say_of(await self._save_budget(budget, self._state.trip.origin))
            return prompts.RULES_NEED_DESTINATION_SAY
        start, end = self._trip_dates(text)
        trip = _Trip(origin, destination, start, end)
        self._state.trip = trip
        if not budget:
            self._state.awaiting_budget = True
            return prompts.RULES_NEED_BUDGET_SAY
        return await self._continue_plan(budget, trip)

    async def _continue_plan(self, budget: int, trip: _Trip) -> str:
        profile = await self._save_budget(budget, trip.origin)
        if not _succeeded(profile):
            return _say_of(profile)
        flights = await self._call(
            ToolName.SEARCH_FLIGHTS,
            {"origin": trip.origin, "destination": trip.destination, "date": trip.start.isoformat(), "time_of_day": "any"},
        )
        return f"{_say_of(profile)} {_say_of(flights)}"

    async def _save_budget(self, budget: int, origin: str) -> ToolOutcome:
        outcome = await self._call(ToolName.UPDATE_PROFILE, {"budget_inr": budget, "home_city": origin})
        if _succeeded(outcome):
            self._state.awaiting_budget = False
        return outcome

    async def _book(self, text: str) -> str:
        trip = self._state.trip
        if trip is None:
            return prompts.RULES_NEED_TRIP_SAY
        activity_day = self._activity_day(text, trip)
        searches = {
            _FLIGHT: (ToolName.SEARCH_FLIGHTS, {"origin": trip.origin, "destination": trip.destination, "date": trip.start.isoformat()}),
            _STAY: (ToolName.SEARCH_STAYS, self._stay_search(text, trip)),
            _ACTIVITY: (ToolName.SEARCH_ACTIVITIES, {"city": trip.destination, "date_from": activity_day.isoformat(), "date_to": activity_day.isoformat()}),
        }
        chosen: list[str] = []
        lowered = text.lower()
        for kind, (tool, arguments) in searches.items():
            outcome = await self._call(tool, arguments)
            if not _succeeded(outcome):
                return _say_of(outcome)
            options = find_options(outcome.data)
            if kind == _STAY and prompts.BEACH_FACING.search(text) and options:
                picked = min(options, key=lambda o: o.get("price_paise", 0))
            else:
                picked = pick_best(options, text)
            if picked is not None:
                chosen.append(picked["id"])
            elif self._asked_for(kind, lowered):
                return self._missing_say(kind)
        if not chosen:
            return prompts.RULES_NOTHING_TO_BOOK_SAY
        hold = await self._call(ToolName.HOLD, {"option_ids": chosen, "idempotency_key": _new_key()})
        return self._offer(ToolName.COMMIT, "hold_id", hold)

    async def _beach_facing(self, text: str) -> str:
        trip = self._state.trip
        if trip is None:
            return prompts.RULES_NEED_TRIP_SAY
        stay = await self._booked_stay()
        if stay is None:
            return await self._book(text)  # no hotel to swap yet, so this is a new booking
        search = await self._call(ToolName.SEARCH_STAYS, self._stay_search(text, trip))
        if not _succeeded(search):
            return _say_of(search)
        options = find_options(search.data)
        if not options:
            return prompts.RULES_NO_REPLACEMENT_SAY
        cheapest = min(options, key=lambda o: o.get("price_paise", 0))
        return await self._propose({"action": "replace", "booking_id": stay["id"], "new_option_id": cheapest["id"]})

    async def _move_flight(self, text: str) -> str:
        days = _weekdays_in(text)
        if not days:
            return prompts.RULES_NEED_DAY_SAY
        flights = await self._booked_flights()
        if not flights:
            return prompts.RULES_NO_CHANGE_TARGET_SAY
        booked = flights[0]
        trip = self._state.trip or self._trip_from_flight(booked)
        if trip is None:
            return prompts.RULES_NEED_TRIP_SAY
        new_day = resolve_weekday(days[-1], after=self._date_of(booked) or trip.start)
        search = await self._call(
            ToolName.SEARCH_FLIGHTS,
            {"origin": trip.origin, "destination": trip.destination, "date": new_day.isoformat()},
        )
        if not _succeeded(search):
            return _say_of(search)
        clock = _item_clock(booked)
        same_flight = " ".join(_string_values(booked)) + (f" {clock[0]}:{clock[1]:02d}" if clock else "")
        replacement = pick_best(find_options(search.data), same_flight)
        if replacement is None:
            return prompts.RULES_NO_REPLACEMENT_SAY
        return await self._propose({"action": "replace", "booking_id": booked["id"], "new_option_id": replacement["id"]})

    async def _drop(self, text: str) -> str:
        bookings = await self._bookings()
        lowered = text.lower()
        for word, kind in (("flight", _FLIGHT), ("hotel", _STAY), ("stay", _STAY)):
            if word in lowered:
                bookings = [b for b in bookings if b["kind"] == kind]
                break
        target = pick_best(bookings, text) or (bookings[0] if len(bookings) == 1 else None)
        if target is None:
            return prompts.RULES_NO_BOOKING_SAY
        return await self._propose({"action": "cancel", "booking_id": target["id"]})

    # ---- helpers ----

    async def _call(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        return await self._toolbox.call(name, arguments)

    async def _propose(self, arguments: dict[str, Any]) -> str:
        return self._offer(ToolName.APPLY_CHANGE, "change_id", await self._call(ToolName.PROPOSE_CHANGE, arguments))

    def _offer(self, confirm_tool: str, id_arg: str, outcome: ToolOutcome) -> str:
        """Speak a hold/proposal and remember it so the traveller's yes can confirm it."""
        pending = self._pending_from(confirm_tool, id_arg, outcome) if _succeeded(outcome) else None
        if pending is None:
            return _say_of(outcome)
        self._state.pending = [pending]
        said = _say_of(outcome)
        phrase = pending.confirm_phrase
        return said if not phrase or phrase in said else f"{said} {phrase}"

    async def _bookings(self) -> list[dict]:
        return find_bookings((await self._call(ToolName.GET_ITINERARY, {})).data)

    async def _booked_flights(self) -> list[dict]:
        return sorted(
            (booking for booking in await self._bookings() if booking["kind"] == _FLIGHT),
            key=lambda booking: str(booking.get("start") or ""),
        )

    def _trip_from_flight(self, flight: dict) -> _Trip | None:
        start = self._date_of(flight)
        origin, destination = flight.get("origin_city"), flight.get("destination_city")
        if start is None or not origin or not destination:
            return None
        return _Trip(origin, destination, start, start + timedelta(days=prompts.DEFAULT_TRIP_NIGHTS))

    async def _booked_stay(self) -> dict | None:
        return next((b for b in await self._bookings() if b["kind"] == _STAY), None)

    def _route(self, text: str) -> tuple[str, str | None]:
        from_match = prompts.FROM_CITY.search(text)
        origin = from_match.group(1) if from_match and from_match.group(1).lower() in prompts.KNOWN_CITIES else prompts.DEFAULT_ORIGIN
        destination = next((c for c in _cities_in(text) if c.lower() != origin.lower()), None)
        return origin, destination

    def _trip_dates(self, text: str) -> tuple[date, date]:
        days = _weekdays_in(text)
        if not days:
            start = next_friday(self._today)
            return start, start + timedelta(days=prompts.DEFAULT_TRIP_NIGHTS)
        start = resolve_weekday(days[0], after=self._today)
        end = resolve_weekday(days[1], after=start) if len(days) > 1 else start + timedelta(days=prompts.DEFAULT_TRIP_NIGHTS)
        return start, end

    def _activity_day(self, text: str, trip: _Trip) -> date:
        days = _weekdays_in(text)
        if days:
            return resolve_weekday(days[-1], after=trip.start, inclusive=True)
        return min(trip.start + timedelta(days=prompts.ACTIVITY_DAY_OFFSET), trip.end)

    def _stay_search(self, text: str, trip: _Trip) -> dict[str, Any]:
        arguments: dict[str, Any] = {"city": trip.destination, "check_in": trip.start.isoformat(), "check_out": trip.end.isoformat()}
        if prompts.BEACH_FACING.search(text):
            arguments["beach_facing"] = True
        return arguments

    def _date_of(self, booking: dict) -> date | None:
        match = re.match(r"\d{4}-\d{2}-\d{2}", str(booking.get("start") or ""))
        return date.fromisoformat(match.group(0)) if match else None

    def _asked_for(self, kind: str, lowered: str) -> bool:
        words = {_FLIGHT: prompts.FLIGHT_WORDS, _STAY: prompts.STAY_WORDS, _ACTIVITY: prompts.ACTIVITY_WORDS}[kind]
        return any(word in lowered for word in words) or (kind == _FLIGHT and clock_time(lowered) is not None)

    def _missing_say(self, kind: str) -> str:
        return {_FLIGHT: prompts.RULES_NO_FLIGHT_SAY, _STAY: prompts.RULES_NO_STAY_SAY, _ACTIVITY: prompts.RULES_NO_ACTIVITY_SAY}[kind]


# ---------------------------------------------------------------------------------------------
# Fallback: a failing provider must not end the conversation
# ---------------------------------------------------------------------------------------------


def _is_rate_limited(error: Exception) -> bool:
    return isinstance(error, RateLimitedError) or _gemini_rate_limited(error)


def _root_cause(error: Exception) -> Exception:
    """The MCP client's anyio TaskGroup wraps every failure in the turn; the wrapper hides what went wrong."""
    while isinstance(error, BaseExceptionGroup) and len(error.exceptions) == 1:
        error = error.exceptions[0]
    return error


def _fallback_notice(error: Exception) -> str:
    if _is_rate_limited(error):
        return prompts.AGENT_RATE_LIMITED_SAY
    if isinstance(error, AgentError):
        return prompts.AGENT_STUCK_SAY
    return prompts.AGENT_UNAVAILABLE_SAY


class FallbackAgent:
    """Answers with `primary`; if its provider fails, `fallback` takes that turn and the traveller is told why."""

    def __init__(self, primary: Agent, fallback: Agent) -> None:
        if primary is None or fallback is None:
            raise ValueError("primary and fallback are required")
        self._primary = primary
        self._fallback = fallback
        self._told: set[str] = set()

    async def respond(self, session: AgentSession, transcript: str) -> str:
        try:
            return await self._primary.respond(session, transcript)
        except Exception as wrapped:  # noqa: BLE001 - any provider failure (404, 401, 429, network) is survivable here
            error = _root_cause(wrapped)
            logger.warning(
                "the AI model failed for session %s (%s: %s); the built-in agent answers this turn",
                session.session_id, type(error).__name__, error,
            )
            reply = await self._fallback.respond(session, transcript)
            if session.session_id in self._told:
                return reply
            self._told.add(session.session_id)
            return f"{_fallback_notice(error)} {reply}"


# ---------------------------------------------------------------------------------------------
# Wiring
# ---------------------------------------------------------------------------------------------


def build_agent(settings: Settings, toolbox_factory: ToolboxFactory) -> Agent:
    """The agent AGENT= asks for. Config already guaranteed its keys exist."""
    if settings.agent == AgentName.RULES:
        return RulesAgent(toolbox_factory)
    if settings.agent == AgentName.GEMINI:
        backend: LlmBackend = GeminiBackend(genai.Client(api_key=settings.gemini_api_key), settings.gemini_model)
    elif settings.agent == AgentName.OPENAI_COMPAT:
        backend = OpenAICompatBackend(
            settings.openai_compat_base_url, settings.openai_compat_model, api_key=settings.openai_compat_api_key
        )
    else:
        raise ValueError(f"unknown agent {settings.agent!r}")
    return FallbackAgent(LlmAgent(backend, toolbox_factory), RulesAgent(toolbox_factory))


def _require_text(value: object, name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
