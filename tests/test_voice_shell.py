"""The trusted shell: utterance recording, checker substitution, planted misquote, and the routes."""

import asyncio
import socket
from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from nomad_mcp.config import load_settings
from nomad_mcp.constants import UtteranceSource
from nomad_mcp.receipts import ReceiptLine
from nomad_mcp.voice.agent import AgentSession
from nomad_mcp.voice.prompts import AGENT_FAILURE_SAY, CHECK_PREFIX, NO_RECEIPT_SAY
from nomad_mcp.voice.routes import PATH_SESSION, PATH_STATE, PATH_TURN, McpLink, register_voice_routes
from nomad_mcp.voice.shell import (
    MAX_TRANSCRIPT_CHARS,
    VoiceAuthError,
    VoiceInputError,
    VoiceSessionGone,
    VoiceShell,
)

BUDGET_PAISE = 5_000_000
FLIGHT_PAISE = 620_000
RECEIPT_SAY = "The flight is six thousand two hundred rupees."
RECEIPT_DISPLAY = "The flight is ₹6,200."
ITINERARY = [{"title": "IndiGo 6E 512", "price_paise": FLIGHT_PAISE}]


def voice_settings(**overrides):
    """The settings the voice routes read; no Gemini key unless a test asks for one."""
    values = dict(
        port=8000,
        plant_misquote_turn=None,
        gemini_api_key=None,
        gemini_live_model="live-model",
        gemini_transcribe_model="transcribe-model",
        gemini_tts_model="tts-model",
        gemini_tts_voice="Kore",
    )
    return SimpleNamespace(**{**values, **overrides})


class ScriptedAgent:
    """Answers with the next scripted reply; an Exception in the script is raised instead.

    `tool_receipt` stands for the tool call a real agent makes each turn: it issues the receipt
    that backs the amounts the reply speaks.
    """

    def __init__(self, *replies, tool_receipt=None):
        self.replies = list(replies)
        self.tool_receipt = tool_receipt
        self.sessions_seen: list[AgentSession] = []
        self.transcripts: list[str] = []

    async def respond(self, session: AgentSession, transcript: str) -> str:
        self.sessions_seen.append(session)
        self.transcripts.append(transcript)
        if self.tool_receipt is not None:
            self.tool_receipt(session.session_id)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def make_shell(sessions, receipt_store, ledger, agent, default_plant_turn=None) -> VoiceShell:
    return VoiceShell(
        sessions=sessions,
        receipts=receipt_store,
        ledger=ledger,
        itinerary_view=lambda session_id: ITINERARY,
        agent=agent,
        default_plant_turn=default_plant_turn,
    )


def flight_receipt_issuer(ledger, receipt_store):
    def issue(session_id) -> None:
        receipt_store.issue(
            session_id,
            "quote",
            [ReceiptLine("IndiGo 6E 512", FLIGHT_PAISE)],
            ledger.balances(session_id),
            RECEIPT_SAY,
            RECEIPT_DISPLAY,
        )

    return issue


@pytest.fixture
def agent(ledger, receipt_store):
    return ScriptedAgent(tool_receipt=flight_receipt_issuer(ledger, receipt_store))


@pytest.fixture
def shell(sessions, receipt_store, ledger, agent):
    return make_shell(sessions, receipt_store, ledger, agent)


@pytest.fixture
def started(shell, ledger):
    created = shell.start_session()
    ledger.fund(created.session_id, BUDGET_PAISE)
    return created


async def turn(shell, created, transcript="hello"):
    return await shell.turn(created.session_id, created.voice_key, transcript)


async def test_turn_records_the_traveller_words_as_a_trusted_utterance(shell, agent, started, sessions):
    agent.replies.append("Hello.")

    await turn(shell, started, "  book the seven ten flight ")

    [utterance] = sessions.utterances(started.session_id)
    assert utterance.text == "book the seven ten flight"
    assert utterance.source == UtteranceSource.VOICE_SHELL
    assert agent.transcripts == ["book the seven ten flight"]


async def test_agent_gets_the_session_mcp_token(shell, agent, started):
    agent.replies.append("Hello.")

    await turn(shell, started)

    assert agent.sessions_seen == [AgentSession(started.session_id, started.mcp_token)]


async def test_receipt_backed_amount_is_spoken_unchanged(shell, agent, started):
    agent.replies.append("The flight is ₹6,200.")

    result = await turn(shell, started)

    assert result["say"] == "The flight is ₹6,200."
    assert result["display"] == "The flight is ₹6,200."
    assert [(e["blocked"], e["paise"]) for e in result["checker_events"]] == [(False, FLIGHT_PAISE)]


async def test_unbacked_amount_is_replaced_by_the_latest_receipt(shell, agent, started):
    agent.replies.append("The flight is ₹7,200.")

    result = await turn(shell, started)

    assert result["say"] == CHECK_PREFIX + RECEIPT_SAY
    assert result["display"] == CHECK_PREFIX + RECEIPT_DISPLAY
    assert "7,200" not in result["say"] + result["display"]
    [event] = result["checker_events"]
    assert event["blocked"] is True and event["ok"] is False
    assert event["paise"] == 720_000 and event["raw"]


async def test_one_unbacked_figure_blocks_a_reply_whose_other_figures_match(shell, agent, started):
    agent.replies.append("The flight is ₹6,200 and the hotel is ₹9,999.")

    result = await turn(shell, started)

    assert result["say"].startswith(CHECK_PREFIX)
    assert [e["blocked"] for e in result["checker_events"]] == [False, True]


async def test_blocked_reply_without_any_receipt_fails_closed(sessions, receipt_store, ledger):
    shell = make_shell(sessions, receipt_store, ledger, ScriptedAgent("That costs ₹6,200."))
    created = shell.start_session()

    result = await turn(shell, created)

    assert result["say"] == CHECK_PREFIX + NO_RECEIPT_SAY
    assert "6,200" not in result["say"]


async def test_reply_without_amounts_passes_through(shell, agent, started):
    agent.replies.append("Which hotel would you like? Arrival is at 7:10.")

    result = await turn(shell, started)

    assert result["say"] == "Which hotel would you like? Arrival is at 7:10."
    assert result["checker_events"] == []


async def test_another_sessions_receipt_does_not_back_an_amount(shell, agent, started, ledger, receipt_store):
    other = shell.start_session()
    ledger.fund(other.session_id, BUDGET_PAISE)
    receipt_store.issue(
        other.session_id, "quote", [ReceiptLine("Hotel", 1_234_500)], ledger.balances(other.session_id), "x", "y"
    )
    agent.replies.append("The hotel is ₹12,345.")

    result = await turn(shell, started)

    assert result["say"].startswith(CHECK_PREFIX)


async def test_an_amount_from_an_earlier_turn_does_not_back_this_turns_reply(sessions, receipt_store, ledger):
    agent = ScriptedAgent("The flight is ₹6,200.", "Still ₹6,200.")
    agent.tool_receipt = None
    shell = make_shell(sessions, receipt_store, ledger, agent)
    created = shell.start_session()
    ledger.fund(created.session_id, BUDGET_PAISE)
    flight_receipt_issuer(ledger, receipt_store)(created.session_id)  # the figure was quoted before the traveller spoke

    result = await turn(shell, created, "what was that again")

    assert result["say"].startswith(CHECK_PREFIX)
    assert [event["blocked"] for event in result["checker_events"]] == [True]


async def test_a_figure_from_this_turns_own_tool_call_is_backed(sessions, receipt_store, ledger):
    agent = ScriptedAgent("Still ₹6,200.", tool_receipt=flight_receipt_issuer(ledger, receipt_store))
    shell = make_shell(sessions, receipt_store, ledger, agent)
    created = shell.start_session()
    ledger.fund(created.session_id, BUDGET_PAISE)

    result = await turn(shell, created, "what was that again")

    assert result["say"] == "Still ₹6,200."


async def test_the_state_snapshot_reads_the_itinerary_before_the_balances(sessions, receipt_store, ledger):
    """The itinerary view sweeps expired holds, which changes the balances; so it must run first."""
    order = []
    shell = VoiceShell(
        sessions=sessions, receipts=receipt_store, ledger=ledger,
        itinerary_view=lambda session_id: order.append("itinerary") or [], agent=ScriptedAgent(),
    )  # fmt: skip
    created = shell.start_session()
    real_balances = ledger.balances
    ledger.balances = lambda session_id: order.append("balances") or real_balances(session_id)

    shell.state(created.session_id, created.voice_key)

    assert order[:2] == ["itinerary", "balances"]


async def test_planted_misquote_hits_the_nth_reply_that_has_an_amount(sessions, receipt_store, ledger):
    agent = ScriptedAgent(
        "Hi there.", "The flight is ₹6,200.", "The flight is ₹6,200.", "The flight is ₹6,200.",
        tool_receipt=flight_receipt_issuer(ledger, receipt_store),
    )
    shell = make_shell(sessions, receipt_store, ledger, agent)
    created = shell.start_session(plant_misquote_turn=2)
    ledger.fund(created.session_id, BUDGET_PAISE)

    replies = [await turn(shell, created) for _ in range(4)]

    blocked = [r["say"].startswith(CHECK_PREFIX) for r in replies]
    assert blocked == [False, False, True, False]  # the greeting does not count; the 2nd amount reply does
    [event] = replies[2]["checker_events"]
    assert event["blocked"] and event["paise"] == FLIGHT_PAISE + 100_000


async def test_default_plant_turn_comes_from_settings(sessions, receipt_store, ledger):
    agent = ScriptedAgent("The flight is ₹6,200.", tool_receipt=flight_receipt_issuer(ledger, receipt_store))
    shell = make_shell(sessions, receipt_store, ledger, agent, default_plant_turn=1)
    created = shell.start_session()
    ledger.fund(created.session_id, BUDGET_PAISE)

    result = await turn(shell, created)

    assert result["say"].startswith(CHECK_PREFIX)


async def test_session_plant_turn_overrides_the_default(sessions, receipt_store, ledger):
    agent = ScriptedAgent(
        "The flight is ₹6,200.", "The flight is ₹6,200.", tool_receipt=flight_receipt_issuer(ledger, receipt_store)
    )
    shell = make_shell(sessions, receipt_store, ledger, agent, default_plant_turn=1)
    created = shell.start_session(plant_misquote_turn=2)
    ledger.fund(created.session_id, BUDGET_PAISE)

    first, second = await turn(shell, created), await turn(shell, created)

    assert (first["say"].startswith(CHECK_PREFIX), second["say"].startswith(CHECK_PREFIX)) == (False, True)


async def test_agent_failure_is_spoken_as_an_apology_and_still_records_the_utterance(shell, agent, started, sessions):
    agent.replies.append(RuntimeError("model fell over"))

    result = await turn(shell, started, "book it")

    assert result["say"] == AGENT_FAILURE_SAY
    assert result["checker_events"] == []
    assert [u.text for u in sessions.utterances(started.session_id)] == ["book it"]


async def test_turn_returns_balances_budget_itinerary_and_verified_receipts(shell, agent, started):
    agent.replies.append("Hello.")

    result = await turn(shell, started)

    assert result["balances"]["available"] == BUDGET_PAISE
    assert sum(result["balances"].values()) == result["budget"] == BUDGET_PAISE
    assert result["itinerary"] == ITINERARY
    [receipt] = result["receipts"]
    assert receipt["kind"] == "quote" and receipt["signature"] and receipt["verified"] is True


async def test_wrong_voice_key_is_refused_and_nothing_is_recorded(shell, agent, started, sessions):
    with pytest.raises(VoiceAuthError):
        await shell.turn(started.session_id, "not-the-key", "hello")

    assert sessions.utterances(started.session_id) == []
    assert agent.transcripts == []


async def test_the_mcp_token_is_not_a_voice_key(shell, started):
    with pytest.raises(VoiceAuthError):
        await shell.turn(started.session_id, started.mcp_token, "hello")


async def test_unknown_session_is_refused(shell):
    with pytest.raises(VoiceAuthError):
        await shell.turn("nosuchsession", "key", "hello")


async def test_missing_credentials_are_refused(shell, started):
    with pytest.raises(VoiceAuthError):
        await shell.turn(started.session_id, "", "hello")


async def test_session_started_before_a_restart_is_reported_gone(sessions, receipt_store, ledger, agent, started):
    restarted = make_shell(sessions, receipt_store, ledger, agent)

    with pytest.raises(VoiceSessionGone):
        await restarted.turn(started.session_id, started.voice_key, "hello")


@pytest.mark.parametrize("transcript", ["", "   ", None, 42])
async def test_empty_or_non_text_transcript_is_refused(shell, started, transcript):
    with pytest.raises(VoiceInputError):
        await turn(shell, started, transcript)


async def test_overlong_transcript_is_refused(shell, started):
    with pytest.raises(VoiceInputError):
        await turn(shell, started, "x" * (MAX_TRANSCRIPT_CHARS + 1))


@pytest.mark.parametrize("bad", [0, -1, True, "2", 1.5])
def test_plant_turn_must_be_a_positive_integer(shell, bad):
    with pytest.raises(VoiceInputError):
        shell.start_session(plant_misquote_turn=bad)


def test_shell_requires_its_collaborators(sessions, receipt_store, ledger):
    with pytest.raises(ValueError):
        VoiceShell(sessions=sessions, receipts=receipt_store, ledger=ledger, itinerary_view=None, agent=ScriptedAgent())


async def test_turns_of_one_session_run_one_at_a_time(sessions, receipt_store, ledger):
    class SlowAgent:
        running = peak = 0

        async def respond(self, session, transcript):
            self.running += 1
            self.peak = max(self.peak, self.running)
            await asyncio.sleep(0.01)
            self.running -= 1
            return "Okay."

    agent = SlowAgent()
    shell = make_shell(sessions, receipt_store, ledger, agent)
    created = shell.start_session()

    await asyncio.gather(*(turn(shell, created, f"say {n}") for n in range(3)))

    assert agent.peak == 1


def test_state_reports_the_ledger_without_asking_the_agent(shell, started, agent):
    result = shell.state(started.session_id, started.voice_key)

    assert result["say"] == "" and result["checker_events"] == []
    assert result["balances"]["available"] == BUDGET_PAISE
    assert result["receipts"] == [] and agent.transcripts == []


def test_state_needs_the_voice_key(shell, started):
    with pytest.raises(VoiceAuthError):
        shell.state(started.session_id, "wrong")


# ---- routes ----


@pytest.fixture
def api(sessions, receipt_store, ledger):
    agent = ScriptedAgent()
    routes: list = []
    service = SimpleNamespace(
        sessions=sessions, receipts=receipt_store, ledger=ledger, itinerary_snapshot=lambda session_id: ITINERARY
    )
    settings = voice_settings()
    shell = register_voice_routes(routes, service, settings, agent=agent)
    return SimpleNamespace(client=TestClient(Starlette(routes=routes)), agent=agent, shell=shell, ledger=ledger, receipts=receipt_store)


def start(api, body=None):
    response = api.client.post(PATH_SESSION, json=body or {})
    assert response.status_code == 200
    return response.json()


def test_session_route_returns_the_credentials_and_the_voice_modes(api):
    created = start(api)

    assert set(created) == {"session_id", "voice_key", "mcp_token", "voice_modes"}
    assert len({created["voice_key"], created["mcp_token"]}) == 2


def test_session_route_accepts_an_empty_body_and_a_plant_turn(api):
    assert api.client.post(PATH_SESSION).status_code == 200
    assert api.client.post(PATH_SESSION, json={"plant_misquote_turn": 3}).status_code == 200


def test_voice_session_accepts_only_configured_flight_sources(api):
    options = api.client.get("/api/voice/flight-sources").json()
    assert options == {"available": ["simulated"], "default": "simulated"}
    assert api.client.post(PATH_SESSION, json={"flight_source": "serpapi"}).status_code == 400
    assert start(api, {"flight_source": "simulated"})["flight_source"] == "simulated"


@pytest.mark.parametrize("body", [{"plant_misquote_turn": 0}, {"plant_misquote_turn": "x"}])
def test_session_route_rejects_a_bad_plant_turn(api, body):
    assert api.client.post(PATH_SESSION, json=body).status_code == 400


def test_session_route_rejects_a_non_object_body(api):
    assert api.client.post(PATH_SESSION, content=b"[1]").status_code == 400


def test_turn_route_runs_the_agent_and_checks_the_reply(api):
    created = start(api)
    api.ledger.fund(created["session_id"], BUDGET_PAISE)
    api.receipts.issue(
        created["session_id"], "quote", [ReceiptLine("Flight", FLIGHT_PAISE)], api.ledger.balances(created["session_id"]), RECEIPT_SAY, RECEIPT_DISPLAY
    )
    api.agent.replies.append("The flight is ₹9,000.")

    response = api.client.post(PATH_TURN, json={**{k: created[k] for k in ("session_id", "voice_key")}, "transcript": "price?"})

    assert response.status_code == 200
    body = response.json()
    assert body["say"] == CHECK_PREFIX + RECEIPT_SAY
    assert body["checker_events"][0]["blocked"] is True
    assert {"balances", "budget", "itinerary", "receipts", "display"} <= set(body)


def test_turn_route_rejects_a_wrong_voice_key(api):
    created = start(api)

    response = api.client.post(PATH_TURN, json={"session_id": created["session_id"], "voice_key": "no", "transcript": "hi"})

    assert response.status_code == 403
    assert api.agent.transcripts == []


@pytest.mark.parametrize("body", [{}, {"transcript": ""}])
def test_turn_route_rejects_bad_requests(api, body):
    created = start(api)

    response = api.client.post(PATH_TURN, json={"session_id": created["session_id"], "voice_key": created["voice_key"], **body})

    assert response.status_code == 400


def test_turn_route_rejects_invalid_json(api):
    assert api.client.post(PATH_TURN, content=b"not json").status_code == 400
    assert api.client.post(PATH_TURN).status_code == 400


def test_turn_route_reports_a_session_from_before_a_restart(api):
    created = start(api)
    api.shell._runtimes.clear()

    response = api.client.post(PATH_TURN, json={"session_id": created["session_id"], "voice_key": created["voice_key"], "transcript": "hi"})

    assert response.status_code == 410


def test_state_route_needs_matching_credentials(api):
    created = start(api)

    ok = api.client.post(PATH_STATE, json={"session_id": created["session_id"], "voice_key": created["voice_key"]})
    bad = api.client.post(PATH_STATE, json={"session_id": created["session_id"], "voice_key": "no"})

    assert ok.status_code == 200 and ok.json()["balances"]["available"] == 0
    assert bad.status_code == 403
    assert api.client.post(PATH_STATE, json={}).status_code == 403
    assert api.client.post(PATH_STATE).status_code == 400


def test_the_voice_key_never_travels_in_a_url(api):
    created = start(api)

    leaked = api.client.get(PATH_STATE, params={"session_id": created["session_id"], "voice_key": created["voice_key"]})

    assert leaked.status_code == 405  # a GET would put the key in every access log


def test_register_refuses_a_service_missing_what_the_shell_needs(sessions, receipt_store, ledger):
    service = SimpleNamespace(sessions=sessions, receipts=receipt_store, ledger=ledger)
    settings = voice_settings()

    with pytest.raises(TypeError, match="itinerary_snapshot"):
        register_voice_routes([], service, settings, agent=ScriptedAgent())


# ---- the agent's link to the server's own /mcp ----


def make_request(server):
    return SimpleNamespace(scope={"server": server})


def test_the_link_follows_the_port_the_server_is_really_listening_on():
    link = McpLink("http://127.0.0.1:8000/mcp")

    link.learn_from(make_request(("127.0.0.1", 9123)))

    assert link.url == "http://127.0.0.1:9123/mcp"


@pytest.mark.parametrize("server", [None, ("localhost", None)])
def test_a_request_without_a_server_address_keeps_the_default_link(server):
    link = McpLink("http://127.0.0.1:8000/mcp")

    link.learn_from(make_request(server))

    assert link.url == "http://127.0.0.1:8000/mcp"


def test_a_pinned_link_is_never_overwritten():
    link = McpLink("http://example.test/mcp", pinned=True)

    link.learn_from(make_request(("127.0.0.1", 9123)))

    assert link.url == "http://example.test/mcp"


def test_an_unreachable_mcp_endpoint_is_reported_when_the_session_starts_not_on_every_turn(
    sessions, receipt_store, ledger
):
    service = SimpleNamespace(
        sessions=sessions, receipts=receipt_store, ledger=ledger, itinerary_snapshot=lambda session_id: ITINERARY
    )
    settings = load_settings({"AGENT": "rules"})
    routes: list = []
    register_voice_routes(routes, service, settings, mcp_url=f"http://127.0.0.1:{free_port()}/mcp")

    response = TestClient(Starlette(routes=routes)).post(PATH_SESSION, json={})

    assert response.status_code == 503
    assert "cannot reach this server's own MCP endpoint" in response.json()["error"]


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


# ---- the methods the Gemini voice modes use ----


def test_authenticate_returns_the_agent_session_for_the_right_key(shell, started):
    assert shell.authenticate(started.session_id, started.voice_key) == AgentSession(started.session_id, started.mcp_token)


def test_authenticate_refuses_a_wrong_key(shell, started):
    with pytest.raises(VoiceAuthError):
        shell.authenticate(started.session_id, "wrong")


def test_record_heard_stores_a_trusted_utterance_and_returns_its_time(shell, started, sessions):
    created_at = shell.record_heard(started.session_id, " yes ")

    [utterance] = sessions.utterances(started.session_id)
    assert (utterance.text, utterance.source, utterance.created_at) == ("yes", UtteranceSource.VOICE_SHELL, created_at)


@pytest.mark.parametrize("text", ["", "   ", None, "x" * (MAX_TRANSCRIPT_CHARS + 1)])
def test_record_heard_refuses_empty_or_oversized_text(shell, started, text):
    with pytest.raises(VoiceInputError):
        shell.record_heard(started.session_id, text)


def test_guard_spoken_passes_a_backed_figure_and_does_not_plant_a_misquote(
    sessions, receipt_store, ledger, agent, started
):
    shell = make_shell(sessions, receipt_store, ledger, agent, default_plant_turn=1)
    created = shell.start_session()
    ledger.fund(created.session_id, BUDGET_PAISE)
    since = shell.record_heard(created.session_id, "how much")
    flight_receipt_issuer(ledger, receipt_store)(created.session_id)

    result = shell.guard_spoken(created.session_id, "The flight is ₹6,200.", since=since)

    assert result["say"] == "The flight is ₹6,200."
    assert [e["blocked"] for e in result["checker_events"]] == [False]
    assert shell.last_say(created.session_id, created.voice_key) == "The flight is ₹6,200."


def test_guard_spoken_replaces_an_unbacked_figure_with_the_latest_receipt(shell, started, ledger, receipt_store):
    since = shell.record_heard(started.session_id, "how much")
    flight_receipt_issuer(ledger, receipt_store)(started.session_id)

    result = shell.guard_spoken(started.session_id, "The flight is ₹7,200.", since=since)

    assert result["say"] == CHECK_PREFIX + RECEIPT_SAY
    assert [e["blocked"] for e in result["checker_events"]] == [True]
    assert shell.last_say(started.session_id, started.voice_key) == CHECK_PREFIX + RECEIPT_SAY


async def test_last_say_is_none_before_a_turn_and_the_returned_say_after(shell, agent, started):
    assert shell.last_say(started.session_id, started.voice_key) is None
    agent.replies.append("The flight is ₹7,200.")

    result = await turn(shell, started)

    assert shell.last_say(started.session_id, started.voice_key) == result["say"]


def test_last_say_needs_the_voice_key(shell, started):
    with pytest.raises(VoiceAuthError):
        shell.last_say(started.session_id, "wrong")
