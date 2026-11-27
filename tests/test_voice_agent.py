"""The untrusted agents: LLM loop with fake providers, the rules intent parser, and the MCP link."""

import asyncio
import json
import socket
from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from google.genai import errors as genai_errors
from google.genai import types as gt
from mcp import Client
from mcp.server.mcpserver import MCPServer

from nomad_mcp.config import load_settings
from nomad_mcp.constants import ErrorCode
from nomad_mcp.voice import prompts
from nomad_mcp.voice.agent import (
    MAX_TOOL_CALLS,
    RATE_LIMIT_ATTEMPTS,
    AgentError,
    AgentSession,
    GeminiBackend,
    LlmAgent,
    McpToolbox,
    OpenAICompatBackend,
    RulesAgent,
    ToolName,
    ToolOutcome,
    ToolSpec,
    FallbackAgent,
    MAX_RETRY_WAIT_SECONDS,
    _gemini_retry_delay,
    build_agent,
    clock_time,
    find_bookings,
    find_options,
    http_toolbox_factory,
    parse_rupees,
    resolve_weekday,
)

SESSION = AgentSession("session-1", "token-1")
TODAY = date(2026, 11, 26)  # a Thursday, so F (next Friday) is 27 November
FRIDAY, SATURDAY, SUNDAY, MONDAY = "2026-11-27", "2026-11-28", "2026-11-29", "2026-11-30"
HOLD_TOOL = ToolSpec(
    "hold",
    "Hold options",
    {"type": "object", "properties": {"option_ids": {"anyOf": [{"type": "array"}, {"type": "null"}]}}, "title": "holdArguments"},
)


# ---- shared fakes ----


def outcome(**data) -> ToolOutcome:
    payload = {"ok": True, **data}
    return ToolOutcome(json.dumps(payload), False, payload)


def failure(code: str, say: str) -> ToolOutcome:
    payload = {"ok": False, "error": code, "say": say}
    return ToolOutcome(json.dumps(payload), False, payload)


class FakeToolbox:
    """Answers tool calls from `handlers` (name -> outcome or callable(args) -> outcome) and records them."""

    def __init__(self, handlers=None, tools=()):
        self.handlers = dict(handlers or {})
        self.tools = list(tools)
        self.calls: list[tuple[str, dict]] = []
        self.tokens: list[str] = []

    async def list_tools(self):
        return self.tools

    async def call(self, name, arguments):
        self.calls.append((name, arguments))
        handler = self.handlers[name]
        return handler(arguments) if callable(handler) else handler

    def factory(self):
        @asynccontextmanager
        async def connect(token):
            self.tokens.append(token)
            yield self

        return connect

    def calls_to(self, name):
        return [arguments for called, arguments in self.calls if called == name]


async def no_sleep(_seconds: float) -> None:
    return None


# ---- pure helpers ----


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("fifty thousand", 50_000),
        ("fifty thousand rupees", 50_000),
        ("50000", 50_000),
        ("₹50,000", 50_000),
        ("1.5 lakh", 150_000),
        ("25k", 25_000),
        ("two lakh fifty thousand", 250_000),
        ("fifty five thousand and five hundred", 55_500),
        ("twenty-five thousand", 25_000),
        ("one hundred", 100),
        ("a lot", None),
    ],
)
def test_parse_rupees(text, expected):
    assert parse_rupees(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [("the 7:10 flight", (7, 10)), ("seven ten", (7, 10)), ("nine forty five", (9, 45)), ("kayaking", None)],
)
def test_clock_time(text, expected):
    assert clock_time(text) == expected


def test_resolve_weekday_is_strictly_after_unless_inclusive():
    assert resolve_weekday("friday", after=TODAY) == date(2026, 11, 27)
    assert resolve_weekday("thursday", after=TODAY) == date(2026, 12, 3)
    assert resolve_weekday("thursday", after=TODAY, inclusive=True) == TODAY
    assert resolve_weekday("monday", after=date(2026, 11, 27)) == date(2026, 11, 30)


def test_find_options_collects_option_shaped_dicts_anywhere():
    data = {"options": [{"id": "flight:A:1", "x": 1}, {"nested": {"option_id": "stay:b:1:2"}}, {"id": "other:1"}]}

    assert [o["id"] for o in find_options(data)] == ["flight:A:1", "stay:b:1:2"]


def test_find_bookings_normalises_ids_and_drops_cancelled():
    data = {"bookings": [{"booking_id": "b1", "option_id": "stay:x:1:2"}, {"id": "b2", "kind": "flight", "status": "cancelled"}]}

    assert [(b["id"], b["kind"]) for b in find_bookings(data)] == [("b1", "stay")]


# ---- Gemini ----


def gemini_response(*parts, role="model"):
    return gt.GenerateContentResponse(candidates=[gt.Candidate(content=gt.Content(role=role, parts=list(parts)))])


def call_part(name, **args):
    return gt.Part(function_call=gt.FunctionCall(name=name, args=args))


class FakeGenai:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests: list[SimpleNamespace] = []
        self.aio = SimpleNamespace(models=SimpleNamespace(generate_content=self._generate))

    async def _generate(self, *, model, contents, config):
        self.requests.append(SimpleNamespace(model=model, contents=list(contents), config=config))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def gemini_agent(client, toolbox, **kwargs):
    return LlmAgent(GeminiBackend(client, "gemini-test", sleep=no_sleep), toolbox.factory(), **kwargs)


async def test_gemini_runs_a_tool_then_answers_with_the_tool_result():
    toolbox = FakeToolbox({"hold": outcome(hold_id="h1", say="Holding it.")}, tools=[HOLD_TOOL])
    client = FakeGenai(
        gemini_response(call_part("hold", option_ids=["flight:A:1"])),
        gemini_response(gt.Part(text="Holding it. Say yes to confirm.")),
    )

    reply = await gemini_agent(client, toolbox).respond(SESSION, "book the flight")

    assert reply == "Holding it. Say yes to confirm."
    assert toolbox.calls == [("hold", {"option_ids": ["flight:A:1"]})]
    assert toolbox.tokens == ["token-1"]
    second = client.requests[1].contents
    assert [c.role for c in second] == ["user", "model", "user"]
    response_part = second[2].parts[0].function_response
    assert response_part.name == "hold" and response_part.response["say"] == "Holding it."


async def test_gemini_gets_json_schema_declarations_and_no_automatic_calling():
    toolbox = FakeToolbox({}, tools=[HOLD_TOOL])
    client = FakeGenai(gemini_response(gt.Part(text="Hi.")))

    await gemini_agent(client, toolbox).respond(SESSION, "hello")

    config = client.requests[0].config
    [declaration] = config.tools[0].function_declarations
    assert declaration.name == "hold"
    assert declaration.parameters_json_schema == HOLD_TOOL.input_schema  # anyOf survives untouched
    assert config.automatic_function_calling.disable is True
    assert config.system_instruction == prompts.SYSTEM_PROMPT
    assert client.requests[0].model == "gemini-test"


async def test_gemini_history_carries_over_between_utterances():
    toolbox = FakeToolbox()
    client = FakeGenai(gemini_response(gt.Part(text="One.")), gemini_response(gt.Part(text="Two.")))
    agent = gemini_agent(client, toolbox)

    await agent.respond(SESSION, "first")
    await agent.respond(SESSION, "second")

    assert [c.parts[0].text for c in client.requests[1].contents] == ["first", "One.", "second"]


async def test_gemini_histories_are_per_session():
    toolbox = FakeToolbox()
    client = FakeGenai(gemini_response(gt.Part(text="A.")), gemini_response(gt.Part(text="B.")))
    agent = gemini_agent(client, toolbox)

    await agent.respond(SESSION, "mine")
    await agent.respond(AgentSession("session-2", "token-2"), "theirs")

    assert [c.parts[0].text for c in client.requests[1].contents] == ["theirs"]


async def test_gemini_tool_error_is_passed_back_to_the_model():
    toolbox = FakeToolbox({"hold": ToolOutcome("bad arguments", True)}, tools=[HOLD_TOOL])
    client = FakeGenai(gemini_response(call_part("hold")), gemini_response(gt.Part(text="Sorry.")))

    await gemini_agent(client, toolbox).respond(SESSION, "book")

    sent = client.requests[1].contents[2].parts[0].function_response.response
    assert sent == {"error": "bad arguments"}


async def test_gemini_non_json_tool_text_is_wrapped():
    toolbox = FakeToolbox({"hold": ToolOutcome("plain text", False)}, tools=[HOLD_TOOL])
    client = FakeGenai(gemini_response(call_part("hold")), gemini_response(gt.Part(text="Done.")))

    await gemini_agent(client, toolbox).respond(SESSION, "book")

    assert client.requests[1].contents[2].parts[0].function_response.response == {"result": "plain text"}


async def test_gemini_429_is_retried_with_growing_backoff():
    delays = []

    async def record(seconds):
        delays.append(seconds)

    limited = genai_errors.ClientError(429, {"error": {"message": "slow", "status": "RESOURCE_EXHAUSTED"}})
    client = FakeGenai(limited, limited, gemini_response(gt.Part(text="Hello.")))
    toolbox = FakeToolbox()
    agent = LlmAgent(GeminiBackend(client, "m", sleep=record), toolbox.factory())

    assert await agent.respond(SESSION, "hi") == "Hello."
    assert delays == [1.0, 2.0]


async def test_gemini_overloaded_503_is_retried():
    delays = []

    async def record(seconds):
        delays.append(seconds)

    overloaded = genai_errors.ServerError(503, {"error": {"message": "overloaded", "status": "UNAVAILABLE"}})
    client = FakeGenai(overloaded, gemini_response(gt.Part(text="Hello.")))
    agent = LlmAgent(GeminiBackend(client, "m", sleep=record), FakeToolbox().factory())

    assert await agent.respond(SESSION, "hi") == "Hello."
    assert delays == [1.0]


async def test_gemini_gives_up_after_the_attempt_cap():
    limited = genai_errors.ClientError(429, {"error": {"message": "slow", "status": "RESOURCE_EXHAUSTED"}})
    client = FakeGenai(*[limited] * RATE_LIMIT_ATTEMPTS)
    agent = gemini_agent(client, FakeToolbox())

    with pytest.raises(genai_errors.ClientError):
        await agent.respond(SESSION, "hi")

    assert len(client.requests) == RATE_LIMIT_ATTEMPTS


async def test_gemini_other_errors_are_not_retried():
    client = FakeGenai(genai_errors.ClientError(400, {"error": {"message": "bad", "status": "INVALID_ARGUMENT"}}))
    agent = gemini_agent(client, FakeToolbox())

    with pytest.raises(genai_errors.ClientError):
        await agent.respond(SESSION, "hi")

    assert len(client.requests) == 1


async def test_gemini_empty_candidate_is_an_agent_error():
    agent = gemini_agent(FakeGenai(gt.GenerateContentResponse(candidates=[])), FakeToolbox())

    with pytest.raises(AgentError):
        await agent.respond(SESSION, "hi")


async def test_tool_call_cap_stops_a_runaway_loop_and_rolls_back_the_history():
    toolbox = FakeToolbox({"hold": outcome(say="again")}, tools=[HOLD_TOOL])
    loop = [gemini_response(call_part("hold")) for _ in range(MAX_TOOL_CALLS + 1)]
    client = FakeGenai(*loop, gemini_response(gt.Part(text="Fresh start.")))
    agent = gemini_agent(client, toolbox)

    with pytest.raises(AgentError, match=str(MAX_TOOL_CALLS)):
        await agent.respond(SESSION, "go")
    assert len(toolbox.calls) == MAX_TOOL_CALLS

    await agent.respond(SESSION, "again")
    assert [c.parts[0].text for c in client.requests[-1].contents] == ["again"]  # the failed turn left no residue


async def test_a_failed_turn_does_not_corrupt_later_turns():
    toolbox = FakeToolbox({"hold": outcome(say="ok")}, tools=[HOLD_TOOL])
    client = FakeGenai(
        gemini_response(call_part("hold")),
        gt.GenerateContentResponse(candidates=[]),
        gemini_response(gt.Part(text="Recovered.")),
    )
    agent = gemini_agent(client, toolbox)

    with pytest.raises(AgentError):
        await agent.respond(SESSION, "first")
    assert await agent.respond(SESSION, "second") == "Recovered."
    assert [c.parts[0].text for c in client.requests[-1].contents] == ["second"]


async def test_empty_model_answer_is_an_agent_error():
    agent = gemini_agent(FakeGenai(gemini_response(gt.Part(text="   "))), FakeToolbox())

    with pytest.raises(AgentError):
        await agent.respond(SESSION, "hi")


async def test_blank_transcript_is_refused():
    with pytest.raises(ValueError):
        await gemini_agent(FakeGenai(), FakeToolbox()).respond(SESSION, " ")


# ---- OpenAI-compatible ----


def openai_agent(handler, toolbox, **kwargs):
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    backend = OpenAICompatBackend("http://llm.test/v1/", "tiny", api_key="sekret", http=http, sleep=no_sleep, **kwargs)
    return LlmAgent(backend, toolbox.factory())


def chat(message):
    return httpx.Response(200, json={"choices": [{"message": message}]})


async def test_openai_runs_a_tool_then_answers():
    requests = []
    replies = [
        chat({"content": None, "tool_calls": [{"id": "c1", "function": {"name": "hold", "arguments": '{"option_ids": ["x"]}'}}]}),
        chat({"content": "Holding. Say yes."}),
    ]

    def handler(request):
        requests.append(request)
        return replies.pop(0)

    toolbox = FakeToolbox({"hold": outcome(say="Holding.")}, tools=[HOLD_TOOL])

    reply = await openai_agent(handler, toolbox).respond(SESSION, "book it")

    assert reply == "Holding. Say yes."
    assert toolbox.calls == [("hold", {"option_ids": ["x"]})]
    first, second = (json.loads(r.content) for r in requests)
    assert str(requests[0].url) == "http://llm.test/v1/chat/completions"
    assert requests[0].headers["authorization"] == "Bearer sekret"
    assert first["messages"][0] == {"role": "system", "content": prompts.SYSTEM_PROMPT}
    assert first["tools"][0]["function"]["parameters"] == HOLD_TOOL.input_schema
    tool_message = second["messages"][-1]
    assert tool_message["role"] == "tool" and tool_message["tool_call_id"] == "c1"
    assert json.loads(tool_message["content"])["say"] == "Holding."
    assert second["messages"][-2]["tool_calls"][0]["function"]["arguments"] == '{"option_ids": ["x"]}'


async def test_openai_gives_calls_a_local_id_when_the_server_sends_none():
    requests = []
    replies = [
        chat({"content": "", "tool_calls": [{"function": {"name": "hold", "arguments": {"option_ids": []}}}]}),
        chat({"content": "Done."}),
    ]

    def handler(request):
        requests.append(json.loads(request.content))
        return replies.pop(0)

    toolbox = FakeToolbox({"hold": outcome(say="ok")}, tools=[HOLD_TOOL])

    await openai_agent(handler, toolbox).respond(SESSION, "go")

    assert requests[1]["messages"][-1]["tool_call_id"] == "call_0"


async def test_openai_without_a_key_sends_no_authorization_header():
    seen = []

    def handler(request):
        seen.append(request.headers.get("authorization"))
        return chat({"content": "Hi."})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    agent = LlmAgent(OpenAICompatBackend("http://localhost:11434/v1", "llama", http=http), FakeToolbox().factory())

    await agent.respond(SESSION, "hello")

    assert seen == [None]


async def test_openai_429_is_retried_then_succeeds():
    replies = [httpx.Response(429), httpx.Response(429), chat({"content": "Hello."})]

    reply = await openai_agent(lambda request: replies.pop(0), FakeToolbox()).respond(SESSION, "hi")

    assert reply == "Hello." and replies == []


async def test_openai_server_error_is_an_agent_error_and_not_retried():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(500, text="boom")

    with pytest.raises(AgentError, match="500"):
        await openai_agent(handler, FakeToolbox()).respond(SESSION, "hi")

    assert len(calls) == 1


@pytest.mark.parametrize(
    "message",
    [
        {"content": None, "tool_calls": [{"id": "c", "function": {"name": "hold", "arguments": "{not json"}}]},
        {"content": None, "tool_calls": [{"id": "c", "function": {"name": "hold", "arguments": "[1]"}}]},
    ],
)
async def test_openai_unreadable_tool_arguments_fail_loudly(message):
    with pytest.raises(AgentError):
        await openai_agent(lambda request: chat(message), FakeToolbox()).respond(SESSION, "go")


async def test_openai_unexpected_response_shape_is_an_agent_error():
    with pytest.raises(AgentError):
        await openai_agent(lambda request: httpx.Response(200, json={"nope": 1}), FakeToolbox()).respond(SESSION, "hi")


def test_openai_backend_needs_a_base_url_and_model():
    with pytest.raises(ValueError):
        OpenAICompatBackend("", "m")
    with pytest.raises(ValueError):
        OpenAICompatBackend("http://x", "")


# ---- MCP link ----


@pytest.fixture
def probe_server():
    server = MCPServer("probe")

    @server.tool()
    def echo(text: str, count: int = 1) -> dict:
        """Echo the text."""
        return {"ok": True, "say": text * count}

    return server


async def test_mcp_toolbox_lists_and_calls_tools(probe_server):
    async with Client(probe_server) as client:
        toolbox = McpToolbox(client)

        [tool] = await toolbox.list_tools()
        result = await toolbox.call("echo", {"text": "ab", "count": 2})

    assert tool.name == "echo" and tool.input_schema["required"] == ["text"]
    assert result.data == {"ok": True, "say": "abab"} and not result.is_error


async def test_mcp_toolbox_turns_rejected_calls_into_error_outcomes(probe_server):
    async with Client(probe_server) as client:
        toolbox = McpToolbox(client)

        unknown = await toolbox.call("nope", {})
        invalid = await toolbox.call("echo", {"count": "x"})

    assert unknown.is_error and invalid.is_error


async def test_http_toolbox_sends_the_bearer_token_to_the_mcp_endpoint(probe_server):
    app = probe_server.streamable_http_app()
    authorizations = []

    async def spy(scope, receive, send):
        if scope["type"] == "http":
            authorizations.extend(v.decode() for k, v in scope["headers"] if k == b"authorization")
        await app(scope, receive, send)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(spy, host="127.0.0.1", port=port, log_level="warning"))
    serving = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.02)
    try:
        async with http_toolbox_factory(f"http://127.0.0.1:{port}/mcp")("tok-abc") as toolbox:
            result = await toolbox.call("echo", {"text": "hi"})
    finally:
        server.should_exit = True
        await serving

    assert result.data["say"] == "hi"
    assert set(authorizations) == {"Bearer tok-abc"}


def test_toolbox_factory_validates_its_inputs():
    with pytest.raises(ValueError):
        http_toolbox_factory("")
    with pytest.raises(ValueError):
        McpToolbox(None)


# ---- build_agent ----


def test_build_agent_picks_the_configured_agent():
    factory = FakeToolbox().factory()

    rules = build_agent(load_settings({"AGENT": "rules"}), factory)
    gemini = build_agent(load_settings({"GEMINI_API_KEY": "k"}), factory)
    compat = build_agent(
        load_settings({"AGENT": "openai_compat", "OPENAI_COMPAT_BASE_URL": "http://x/v1", "OPENAI_COMPAT_MODEL": "m"}),
        factory,
    )

    assert isinstance(rules, RulesAgent)
    assert isinstance(gemini, FallbackAgent) and isinstance(gemini._fallback, RulesAgent)
    assert isinstance(gemini._primary, LlmAgent) and isinstance(gemini._primary._backend, GeminiBackend)
    assert isinstance(compat, FallbackAgent) and isinstance(compat._primary._backend, OpenAICompatBackend)


# ---- rules agent ----


def flight(code, hhmm, day, price, airline="IndiGo", number=""):
    return {
        "id": f"flight:{code}:{day}",
        "kind": "flight",
        "title": f"{airline} {number or code}",
        "start": f"{day}T{hhmm}:00+05:30",
        "price_paise": price,
        "attrs": {"airline": airline, "destination_city": "Goa"},
    }


def stay(hotel_id, name, per_night, beach=False):
    return {
        "id": f"stay:{hotel_id}:{FRIDAY}:{MONDAY}",
        "kind": "stay",
        "title": name,
        "price_paise": per_night * 3,
        "attrs": {"beach_facing": beach},
    }


def activity(activity_id, name, day, price):
    return {"id": f"activity:{activity_id}:{day}", "kind": "activity", "title": name, "start": f"{day}T08:00:00+05:30", "price_paise": price}


def search_flights(arguments):
    day = arguments["date"]
    return outcome(options=[flight("6E512", "07:10", day, 620_000, number="6E 512"), flight("AI567", "09:40", day, 690_000, "Air India", "AI 567")], say="Two flights.")


def search_stays(arguments):
    options = [stay("casa-calangute", "Casa Calangute", 400_000), stay("sea-breeze-candolim", "Sea Breeze Candolim", 550_000, True), stay("taj-fort-aguada", "Taj Fort Aguada", 1_400_000, True)]
    if arguments.get("beach_facing"):
        options = [o for o in options if o["attrs"]["beach_facing"]]
    return outcome(options=options, say="Stays.")


def search_activities(arguments):
    day = arguments["date_from"]
    return outcome(options=[activity("kayaking", "Kayaking", day, 250_000), activity("scuba", "Scuba diving", day, 450_000)], say="Activities.")


ITINERARY = outcome(
    bookings=[
        {"booking_id": "b-flight", "kind": "flight", "title": "IndiGo 6E 512", "start": f"{FRIDAY}T07:10:00+05:30", "status": "booked"},
        {"booking_id": "b-stay", "kind": "stay", "title": "Casa Calangute", "status": "booked"},
        {"booking_id": "b-kayak", "kind": "activity", "title": "Kayaking", "status": "booked"},
    ]
)


@pytest.fixture
def toolbox():
    return FakeToolbox(
        {
            ToolName.UPDATE_PROFILE: outcome(say="Budget set to fifty thousand rupees."),
            ToolName.SEARCH_FLIGHTS: search_flights,
            ToolName.SEARCH_STAYS: search_stays,
            ToolName.SEARCH_ACTIVITIES: search_activities,
            ToolName.HOLD: outcome(hold_id="h1", token="t1", confirm_phrase="Say yes, book it.", say="Holding three items."),
            ToolName.COMMIT: outcome(say="Booked."),
            ToolName.GET_ITINERARY: ITINERARY,
            ToolName.PROPOSE_CHANGE: outcome(change_id="c1", token="ct1", confirm_phrase="Say yes to change it.", say="Here is the change."),
            ToolName.APPLY_CHANGE: outcome(say="Changed."),
            ToolName.RECONCILE: outcome(say="Eighteen thousand rupees committed."),
        }
    )


@pytest.fixture
def rules(toolbox):
    return RulesAgent(toolbox.factory(), today=lambda: TODAY)


async def say(rules, text):
    return await rules.respond(SESSION, text)


async def plan(rules):
    await say(rules, "Plan Goa, Friday to Monday, budget fifty thousand")


async def test_plan_sets_the_budget_and_searches_the_outbound_flights(rules, toolbox):
    reply = await say(rules, "Plan Goa, Friday to Monday, budget fifty thousand")

    assert toolbox.calls_to(ToolName.UPDATE_PROFILE) == [{"budget_inr": 50_000, "home_city": "Bangalore"}]
    assert toolbox.calls_to(ToolName.SEARCH_FLIGHTS) == [
        {"origin": "Bangalore", "destination": "Goa", "date": FRIDAY, "time_of_day": "any"}
    ]
    assert reply == "Budget set to fifty thousand rupees. Two flights."


async def test_plan_understands_a_home_city_and_other_budget_words(rules, toolbox):
    await say(rules, "Plan a trip from Delhi to Jaipur this Friday to Sunday with a budget of 1.5 lakh rupees")

    assert toolbox.calls_to(ToolName.UPDATE_PROFILE) == [{"budget_inr": 150_000, "home_city": "Delhi"}]
    [search] = toolbox.calls_to(ToolName.SEARCH_FLIGHTS)
    assert (search["origin"], search["destination"]) == ("Delhi", "Jaipur")


async def test_plan_without_a_budget_waits_and_uses_the_next_amount(rules, toolbox):
    reply = await say(rules, "Plan Goa Friday to Monday")

    assert toolbox.calls_to(ToolName.UPDATE_PROFILE) == []
    assert reply.endswith(prompts.RULES_NEED_BUDGET_SAY)
    assert toolbox.calls_to(ToolName.SEARCH_FLIGHTS) == []

    await say(rules, "Around fifty thousand rupees.")

    assert toolbox.calls_to(ToolName.UPDATE_PROFILE)[0]["budget_inr"] == 50_000
    assert len(toolbox.calls_to(ToolName.SEARCH_FLIGHTS)) == 1


async def test_plan_without_a_destination_asks_where(rules, toolbox):
    assert await say(rules, "Plan my trip, budget fifty thousand") == prompts.RULES_NEED_DESTINATION_SAY
    assert toolbox.calls == []


async def test_booking_before_planning_asks_to_plan_first(rules, toolbox):
    assert await say(rules, "Book the seven ten flight") == prompts.RULES_NEED_TRIP_SAY
    assert toolbox.calls == []


async def test_booking_the_finale_trio_holds_exactly_those_three_options(rules, toolbox):
    await plan(rules)

    reply = await say(rules, "Book the seven ten flight, Casa Calangute for three nights, and the kayaking")

    [hold] = toolbox.calls_to(ToolName.HOLD)
    assert hold["option_ids"] == [
        f"flight:6E512:{FRIDAY}",
        f"stay:casa-calangute:{FRIDAY}:{MONDAY}",
        f"activity:kayaking:{SUNDAY}",
    ]
    assert hold["idempotency_key"]
    assert reply == "Holding three items. Say yes, book it."  # the hold's say, then the server's confirm phrase


async def test_flight_is_matched_by_time_digits_or_airline(rules, toolbox):
    await plan(rules)

    await say(rules, "Book the 9:40 flight")
    await say(rules, "Book the Air India flight")
    await say(rules, "Book the IndiGo flight")

    assert [h["option_ids"] for h in toolbox.calls_to(ToolName.HOLD)] == [
        [f"flight:AI567:{FRIDAY}"],
        [f"flight:AI567:{FRIDAY}"],
        [f"flight:6E512:{FRIDAY}"],
    ]


async def test_a_hotel_request_does_not_pick_a_flight_just_because_it_lands_in_goa(rules, toolbox):
    await plan(rules)

    await say(rules, "Book Casa Calangute in Goa")

    assert [h["option_ids"] for h in toolbox.calls_to(ToolName.HOLD)] == [[f"stay:casa-calangute:{FRIDAY}:{MONDAY}"]]


async def test_an_unrecognised_flight_asks_instead_of_holding_a_guess(rules, toolbox):
    await plan(rules)

    reply = await say(rules, "Book the Lufthansa flight")

    assert reply == prompts.RULES_NO_FLIGHT_SAY
    assert toolbox.calls_to(ToolName.HOLD) == []


async def test_booking_nothing_recognisable_says_so(rules, toolbox):
    await plan(rules)

    assert await say(rules, "Book something nice") == prompts.RULES_NOTHING_TO_BOOK_SAY


async def test_an_activity_day_can_be_named(rules, toolbox):
    await plan(rules)

    await say(rules, "Book the kayaking on Saturday")

    assert toolbox.calls_to(ToolName.SEARCH_ACTIVITIES)[-1]["date_from"] == SATURDAY


async def test_yes_commits_with_the_travellers_exact_words_and_the_hold_credentials(rules, toolbox):
    await plan(rules)
    await say(rules, "Book the seven ten flight")

    reply = await say(rules, "Yes, book it")

    [commit] = toolbox.calls_to(ToolName.COMMIT)
    assert commit == {
        "hold_id": "h1",
        "token": "t1",
        "confirmation_text": "Yes, book it",
        "idempotency_key": commit["idempotency_key"],
    }
    assert commit["idempotency_key"] and reply == "Booked."


async def test_retrying_a_commit_reuses_the_idempotency_key(rules, toolbox):
    await plan(rules)
    await say(rules, "Book the seven ten flight")
    toolbox.handlers[ToolName.COMMIT] = failure(ErrorCode.CONFIRMATION_REQUIRED, "I need to hear you say it.")

    first = await say(rules, "yes")
    toolbox.handlers[ToolName.COMMIT] = outcome(say="Booked.")
    second = await say(rules, "yes please")

    keys = [c["idempotency_key"] for c in toolbox.calls_to(ToolName.COMMIT)]
    assert first == "I need to hear you say it." and second == "Booked."
    assert len(keys) == 2 and keys[0] == keys[1]


async def test_each_new_hold_gets_a_fresh_idempotency_key(rules, toolbox):
    await plan(rules)

    await say(rules, "Book the seven ten flight")
    await say(rules, "Book the kayaking")

    keys = [h["idempotency_key"] for h in toolbox.calls_to(ToolName.HOLD)]
    assert len(set(keys)) == 2


async def test_a_confirmed_hold_cannot_be_confirmed_twice(rules, toolbox):
    await plan(rules)
    await say(rules, "Book the seven ten flight")
    await say(rules, "yes")

    reply = await say(rules, "yes")

    assert len(toolbox.calls_to(ToolName.COMMIT)) == 1
    assert reply == prompts.RULES_HELP_SAY


async def test_no_declines_and_nothing_is_committed(rules, toolbox):
    await plan(rules)
    await say(rules, "Book the seven ten flight")

    assert await say(rules, "No, wait") == prompts.RULES_DECLINED_SAY
    await say(rules, "yes")

    assert toolbox.calls_to(ToolName.COMMIT) == []


async def test_negation_beats_a_yes_in_the_same_sentence(rules, toolbox):
    await plan(rules)
    await say(rules, "Book the seven ten flight")

    await say(rules, "yes... no, wait")

    assert toolbox.calls_to(ToolName.COMMIT) == []


async def test_a_failed_hold_relays_the_servers_words_and_leaves_nothing_to_confirm(rules, toolbox):
    await plan(rules)
    toolbox.handlers[ToolName.HOLD] = failure(ErrorCode.INSUFFICIENT_FUNDS, "That is two thousand rupees over what's left.")

    reply = await say(rules, "Book the seven ten flight")
    await say(rules, "yes")

    assert reply == "That is two thousand rupees over what's left."
    assert toolbox.calls_to(ToolName.COMMIT) == []


async def test_price_changed_replaces_the_pending_hold_with_the_fresh_quote(rules, toolbox):
    await plan(rules)
    await say(rules, "Book the seven ten flight")
    payload = {"ok": False, "error": ErrorCode.PRICE_CHANGED, "say": "The price moved.", "hold_id": "h2", "token": "t2", "confirm_phrase": "Say yes again."}
    toolbox.handlers[ToolName.COMMIT] = ToolOutcome(json.dumps(payload), False, payload)

    await say(rules, "yes")
    toolbox.handlers[ToolName.COMMIT] = outcome(say="Booked.")
    reply = await say(rules, "yes")

    second = toolbox.calls_to(ToolName.COMMIT)[1]
    assert (second["hold_id"], second["token"]) == ("h2", "t2")
    assert reply == "Booked."


async def test_beach_facing_proposes_replacing_the_stay_with_the_cheapest_beach_option(rules, toolbox):
    await plan(rules)

    reply = await say(rules, "Make it the beach-facing hotel")

    assert toolbox.calls_to(ToolName.SEARCH_STAYS)[-1]["beach_facing"] is True
    assert toolbox.calls_to(ToolName.PROPOSE_CHANGE) == [
        {"action": "replace", "booking_id": "b-stay", "new_option_id": f"stay:sea-breeze-candolim:{FRIDAY}:{MONDAY}"}
    ]
    assert reply == "Here is the change. Say yes to change it."


async def test_beach_facing_with_no_booked_stay_is_a_new_booking(rules, toolbox):
    await plan(rules)
    toolbox.handlers[ToolName.GET_ITINERARY] = outcome(bookings=[])

    await say(rules, "Book the beach-facing hotel")

    assert toolbox.calls_to(ToolName.PROPOSE_CHANGE) == []
    assert toolbox.calls_to(ToolName.HOLD)[0]["option_ids"] == [f"stay:sea-breeze-candolim:{FRIDAY}:{MONDAY}"]


async def test_yes_applies_the_proposed_change_with_its_own_credentials(rules, toolbox):
    await plan(rules)
    await say(rules, "Make it the beach-facing hotel")

    reply = await say(rules, "Yes go ahead")

    [apply] = toolbox.calls_to(ToolName.APPLY_CHANGE)
    assert (apply["change_id"], apply["token"], apply["confirmation_text"]) == ("c1", "ct1", "Yes go ahead")
    assert reply == "Changed."


async def test_moving_the_flight_to_saturday_finds_the_same_flight_a_day_later(rules, toolbox):
    await plan(rules)

    await say(rules, "Move my flight to Saturday")

    assert toolbox.calls_to(ToolName.SEARCH_FLIGHTS)[-1]["date"] == SATURDAY
    assert toolbox.calls_to(ToolName.PROPOSE_CHANGE) == [
        {"action": "replace", "booking_id": "b-flight", "new_option_id": f"flight:6E512:{SATURDAY}"}
    ]


async def test_moving_a_flight_needs_a_day(rules, toolbox):
    await plan(rules)

    assert await say(rules, "Move my flight") == prompts.RULES_NEED_DAY_SAY


async def test_suggestions_follow_the_rebooked_arrival_and_never_hold(rules, toolbox):
    await plan(rules)
    toolbox.handlers[ToolName.GET_ITINERARY] = outcome(
        bookings=[{"booking_id": "b-flight", "kind": "flight", "title": "IndiGo", "start": f"{SATURDAY}T07:10:00+05:30"}]
    )
    toolbox.handlers[ToolName.RECOMMEND] = outcome(say="My top pick is available.")

    reply = await say(rules, "Suggest a hotel and an activity for Sunday")

    assert toolbox.calls_to(ToolName.SEARCH_STAYS)[-1]["check_in"] == SATURDAY
    assert len(toolbox.calls_to(ToolName.RECOMMEND)) == 2
    assert toolbox.calls_to(ToolName.HOLD) == []
    assert "My top pick is available." in reply


async def test_the_knock_on_question_is_asked_and_cancel_it_applies_it(rules, toolbox):
    knock_on = "Moving the flight to Saturday leaves Friday's hotel night unused. Cancel it for an eight hundred rupee fee, or keep it?"
    toolbox.handlers[ToolName.APPLY_CHANGE] = lambda args: (
        outcome(say="Moved.", follow_ups=[{"change_id": "c2", "token": "ct2", "say": knock_on}])
        if args["change_id"] == "c1"
        else outcome(say="Night cancelled.")
    )
    await plan(rules)
    await say(rules, "Move my flight to Saturday")

    reply = await say(rules, "yes")
    final = await say(rules, "Cancel it")

    assert reply == f"Moved. {knock_on}"
    [_, follow_up] = toolbox.calls_to(ToolName.APPLY_CHANGE)
    assert (follow_up["change_id"], follow_up["token"], follow_up["confirmation_text"]) == ("c2", "ct2", "Cancel it")
    assert final == "Night cancelled."


async def test_keep_it_declines_the_knock_on_and_applies_nothing(rules, toolbox):
    toolbox.handlers[ToolName.APPLY_CHANGE] = outcome(
        say="Moved.", follow_ups=[{"change_id": "c2", "token": "ct2", "say": "Cancel the night, or keep it?"}]
    )
    await plan(rules)
    await say(rules, "Move my flight to Saturday")
    await say(rules, "yes")

    reply = await say(rules, "Keep it")

    assert reply == prompts.RULES_DECLINED_SAY
    assert len(toolbox.calls_to(ToolName.APPLY_CHANGE)) == 1


async def test_a_follow_up_whose_say_the_server_already_included_is_not_repeated(rules, toolbox):
    toolbox.handlers[ToolName.APPLY_CHANGE] = outcome(
        say="Moved. Cancel the night, or keep it?", follow_ups=[{"change_id": "c2", "token": "ct2", "say": "Cancel the night, or keep it?"}]
    )
    await plan(rules)
    await say(rules, "Move my flight to Saturday")

    assert await say(rules, "yes") == "Moved. Cancel the night, or keep it?"


async def test_dropping_the_kayaking_proposes_cancelling_that_booking(rules, toolbox):
    await plan(rules)

    await say(rules, "Drop the kayaking")

    assert toolbox.calls_to(ToolName.PROPOSE_CHANGE) == [{"action": "cancel", "booking_id": "b-kayak"}]


async def test_dropping_by_kind_picks_the_only_booking_of_that_kind(rules, toolbox):
    await plan(rules)

    await say(rules, "Cancel the hotel")

    assert toolbox.calls_to(ToolName.PROPOSE_CHANGE) == [{"action": "cancel", "booking_id": "b-stay"}]


async def test_dropping_something_unknown_asks_which_booking(rules, toolbox):
    await plan(rules)

    assert await say(rules, "Drop the paragliding") == prompts.RULES_NO_BOOKING_SAY
    assert toolbox.calls_to(ToolName.PROPOSE_CHANGE) == []


async def test_cancelled_bookings_cannot_be_dropped_again(rules, toolbox):
    await plan(rules)
    toolbox.handlers[ToolName.GET_ITINERARY] = outcome(
        bookings=[{"booking_id": "b-kayak", "kind": "activity", "title": "Kayaking", "status": "cancelled"}]
    )

    assert await say(rules, "Drop the kayaking") == prompts.RULES_NO_BOOKING_SAY


async def test_reconcile_speaks_the_servers_closing_statement(rules, toolbox):
    for phrase in ("What's my total?", "Reconcile please", "Where do we stand"):
        assert await say(rules, phrase) == "Eighteen thousand rupees committed."


async def test_unknown_phrases_get_the_help_text(rules, toolbox):
    assert await say(rules, "Sing me a song") == prompts.RULES_HELP_SAY
    assert toolbox.calls == []


async def test_an_unrelated_phrase_while_waiting_reminds_the_traveller_of_the_question(rules, toolbox):
    await plan(rules)
    await say(rules, "Book the seven ten flight")

    reply = await say(rules, "Hmm interesting")

    assert reply.startswith(prompts.RULES_STILL_WAITING_SAY) and "Say yes, book it." in reply


async def test_sessions_do_not_share_trip_or_pending_state(rules, toolbox):
    await plan(rules)
    await say(rules, "Book the seven ten flight")

    other = await rules.respond(AgentSession("session-2", "token-2"), "yes")

    assert other == prompts.RULES_HELP_SAY
    assert toolbox.calls_to(ToolName.COMMIT) == []
    assert "token-2" in toolbox.tokens


async def test_tool_failures_are_relayed_not_swallowed(rules, toolbox):
    toolbox.handlers[ToolName.UPDATE_PROFILE] = failure(ErrorCode.BAD_INPUT, "That budget is not valid.")

    reply = await say(rules, "Plan Goa Friday to Monday budget fifty thousand")

    assert reply == "That budget is not valid."
    assert toolbox.calls_to(ToolName.SEARCH_FLIGHTS) == []


# ---- a failing model must not end the conversation ----


def limited(retry_delay=None):
    details = [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": retry_delay}] if retry_delay else []
    return genai_errors.ClientError(429, {"error": {"message": "slow", "status": "RESOURCE_EXHAUSTED", "details": details}})


async def test_gemini_waits_as_long_as_it_is_told_to():
    delays = []

    async def record(seconds):
        delays.append(seconds)

    client = FakeGenai(limited("3s"), gemini_response(gt.Part(text="Hello.")))
    agent = LlmAgent(GeminiBackend(client, "m", sleep=record), FakeToolbox().factory())

    assert await agent.respond(SESSION, "hi") == "Hello."
    assert delays == [3.0]


async def test_gemini_does_not_make_the_traveller_wait_longer_than_the_cap():
    delays = []

    async def record(seconds):
        delays.append(seconds)

    client = FakeGenai(limited(f"{int(MAX_RETRY_WAIT_SECONDS) + 5}s"), gemini_response(gt.Part(text="never reached")))
    agent = LlmAgent(GeminiBackend(client, "m", sleep=record), FakeToolbox().factory())

    with pytest.raises(genai_errors.ClientError):
        await agent.respond(SESSION, "hi")

    assert delays == [] and len(client.requests) == 1


@pytest.mark.parametrize("raw, expected", [("12s", 12.0), ("0.5s", 0.5), ("soon", None), (None, None)])
def test_the_retry_delay_is_read_from_the_provider_error(raw, expected):
    assert _gemini_retry_delay(limited(raw)) == expected


def test_a_provider_error_without_details_has_no_retry_delay():
    assert _gemini_retry_delay(RuntimeError("boom")) is None


class StubAgent:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    async def respond(self, session, transcript):
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


async def test_a_working_model_is_left_alone():
    fallback = StubAgent("never")
    agent = FallbackAgent(StubAgent("From the model."), fallback)

    assert await agent.respond(SESSION, "hi") == "From the model."
    assert fallback.calls == 0


async def test_a_failing_model_hands_the_turn_to_the_built_in_agent_and_says_so_once():
    agent = FallbackAgent(
        StubAgent(genai_errors.ClientError(404, {"error": {"message": "gone"}}), RuntimeError("again")),
        StubAgent("First answer.", "Second answer."),
    )

    first = await agent.respond(SESSION, "hi")
    second = await agent.respond(SESSION, "again")

    assert first == f"{prompts.AGENT_UNAVAILABLE_SAY} First answer."
    assert second == "Second answer."  # already told


async def test_a_session_that_is_rate_limited_is_told_so_not_that_the_service_is_down():
    agent = FallbackAgent(StubAgent(limited("60s")), StubAgent("Built-in."))

    assert await agent.respond(SESSION, "hi") == f"{prompts.AGENT_RATE_LIMITED_SAY} Built-in."


async def test_each_session_is_told_separately():
    agent = FallbackAgent(StubAgent(RuntimeError("x"), RuntimeError("y")), StubAgent("A.", "B."))

    first = await agent.respond(AgentSession("one", "t"), "hi")
    second = await agent.respond(AgentSession("two", "t"), "hi")

    assert first.startswith(prompts.AGENT_UNAVAILABLE_SAY) and second.startswith(prompts.AGENT_UNAVAILABLE_SAY)


async def test_when_the_built_in_agent_fails_too_the_error_reaches_the_shell():
    agent = FallbackAgent(StubAgent(RuntimeError("model")), StubAgent(ValueError("rules")))

    with pytest.raises(ValueError, match="rules"):
        await agent.respond(SESSION, "hi")


def test_fallback_needs_both_agents():
    with pytest.raises(ValueError):
        FallbackAgent(None, StubAgent())


async def test_a_rate_limit_inside_the_mcp_task_group_is_still_reported_as_a_rate_limit():
    # The MCP client runs the turn in an anyio TaskGroup, which wraps every error in an ExceptionGroup.
    agent = FallbackAgent(StubAgent(ExceptionGroup("tg", [limited("60s")])), StubAgent("Built-in."))

    assert await agent.respond(SESSION, "hi") == f"{prompts.AGENT_RATE_LIMITED_SAY} Built-in."


async def test_a_model_stuck_in_a_tool_loop_is_not_reported_as_the_service_being_down():
    stuck = ExceptionGroup("tg", [AgentError("the model asked for more than 8 tool calls in one turn")])
    agent = FallbackAgent(StubAgent(stuck), StubAgent("Built-in."))

    assert await agent.respond(SESSION, "hi") == f"{prompts.AGENT_STUCK_SAY} Built-in."
