"""The MCP surface end to end: a real server on a local port, a real MCP client, the twelve tools.

A real socket is used because in-process ASGI transports buffer streamed responses, which would
deadlock the elicitation round trip this file needs to test.
"""

from __future__ import annotations

import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from typing import Any

import httpx
import httpx2
import pytest
import uvicorn
from booking_harness import CASA, KAYAKING, World, day, flight_out, make_world
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp_types import ElicitRequestFormParams, ElicitResult

from nomad_mcp.app import create_app
from nomad_mcp.constants import Account, ErrorCode, UtteranceSource
from nomad_mcp.receipts import Receipt, verify_signature

TOOLS = {
    "search_flights", "search_stays", "search_activities", "recommend", "get_profile", "update_profile",
    "get_itinerary", "hold", "commit", "propose_change", "apply_change", "reconcile", "get_travel_guidance", "send_itinerary_email",
}  # fmt: skip
STARTUP_TIMEOUT_SECONDS = 10
SHUTDOWN_TIMEOUT_SECONDS = 5


@dataclass
class Live:
    world: World
    base_url: str

    @property
    def mcp_url(self) -> str:
        return f"{self.base_url}/mcp"


@contextmanager
def serve(world: World) -> Iterator[str]:
    """The whole app on a real local port; yields its base URL."""
    server = uvicorn.Server(
        uvicorn.Config(create_app(world.service.settings, world.service), host="127.0.0.1", port=0, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + STARTUP_TIMEOUT_SECONDS
    while not server.started:
        assert time.monotonic() < deadline, "server did not start"
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(SHUTDOWN_TIMEOUT_SECONDS)


@pytest.fixture
def live() -> Live:
    world = make_world(budget_rupees=None)
    with serve(world) as base_url:
        yield Live(world, base_url)


@asynccontextmanager
async def connect(
    live: Live, *, bearer: str | None = None, elicit: Callable[[str], bool | None] | None = None,
    mode: str = "legacy",
) -> AsyncIterator[Client]:
    """An MCP client; `elicit` answers a question with True/False, or None to decline to answer."""
    headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}

    async def on_elicit(_context: Any, params: ElicitRequestFormParams) -> ElicitResult:
        answer = elicit(params.message)
        if answer is None:
            return ElicitResult(action="decline")
        return ElicitResult(action="accept", content={"confirm": answer})

    async with httpx2.AsyncClient(headers=headers) as http:
        transport = streamable_http_client(live.mcp_url, http_client=http)
        async with Client(transport, mode=mode, elicitation_callback=on_elicit if elicit else None) as client:
            yield client


async def call(client: Client, tool: str, **arguments: Any) -> dict[str, Any]:
    result = await client.call_tool(tool, arguments)
    assert not result.is_error, result
    return result.structured_content


def new_sandbox(live: Live, budget: int = 50_000) -> tuple[str, str]:
    created = live.world.service.sessions.create_session()
    assert live.world.service.update_profile(created.session_id, budget_inr=budget)["ok"]
    return created.session_id, created.mcp_token


# ---- the surface -----------------------------------------------------------------------


async def test_all_expected_tools_are_listed(live):
    session_id, token = new_sandbox(live)
    async with connect(live, bearer=token) as client:
        listed = await client.list_tools()
    assert {tool.name for tool in listed.tools} == TOOLS
    assert len(listed.tools) == len(TOOLS)
    for tool in listed.tools:
        assert tool.description, tool.name
        for name, schema in tool.input_schema.get("properties", {}).items():
            assert schema.get("description"), (tool.name, name)


async def test_a_tool_that_takes_money_requires_a_confirmation_argument(live):
    _, token = new_sandbox(live)
    async with connect(live, bearer=token) as client:
        schemas = {t.name: t.input_schema for t in (await client.list_tools()).tools}
    assert {"hold_id", "token", "confirmation_text", "idempotency_key"} <= set(schemas["commit"]["required"])
    assert {"change_id", "token", "confirmation_text", "idempotency_key"} <= set(schemas["apply_change"]["required"])
    assert "confirmation_text" not in schemas["hold"]["properties"]


# ---- sessions --------------------------------------------------------------------------


async def test_a_bearer_token_selects_its_own_sandbox(live):
    session_id, token = new_sandbox(live, budget=30_000)
    other_id, other_token = new_sandbox(live, budget=70_000)
    async with connect(live, bearer=token) as mine, connect(live, bearer=other_token) as theirs:
        assert (await call(mine, "get_profile"))["budget_paise"] == 3_000_000
        assert (await call(theirs, "get_profile"))["budget_paise"] == 7_000_000
    assert session_id != other_id


async def test_a_bearer_token_that_matches_nothing_is_refused_not_given_a_blank_sandbox(live):
    async with connect(live, bearer="not-a-real-token") as client:
        refused = await call(client, "get_profile")
    assert refused["ok"] is False and refused["error"] == ErrorCode.BAD_INPUT


async def test_without_a_token_the_mcp_session_id_keys_a_sandbox_that_starts_empty(live):
    async with connect(live) as client:
        assert (await call(client, "get_profile"))["budget_paise"] == 0
        assert (await call(client, "update_profile", budget_inr=20_000))["budget_paise"] == 2_000_000
        assert (await call(client, "get_profile"))["budget_paise"] == 2_000_000
    async with connect(live) as fresh_connection:  # a new connection is a new sandbox
        assert (await call(fresh_connection, "get_profile"))["budget_paise"] == 0


async def test_url_only_auto_client_negotiates_an_isolated_trip(live):
    async with connect(live, mode="auto") as client, connect(live, mode="auto") as other:
        assert (await call(client, "search_flights", origin="Bengaluru", destination="Goa", date="friday"))["ok"]
        assert (await call(client, "update_profile", budget_inr=20_000))["budget_paise"] == 2_000_000
        assert (await call(client, "get_profile"))["budget_paise"] == 2_000_000
        assert (await call(other, "get_profile"))["budget_paise"] == 0


async def test_authenticated_auto_client_can_use_discovery(live):
    _, token = new_sandbox(live, budget=40_000)
    async with connect(live, bearer=token, mode="auto") as client:
        assert (await call(client, "get_profile"))["budget_paise"] == 4_000_000


# ---- a trip over MCP -------------------------------------------------------------------


async def test_a_trip_planned_over_mcp_reconciles(live):
    session_id, token = new_sandbox(live)
    sessions = live.world.service.sessions
    async with connect(live, bearer=token) as client:
        found = await call(client, "search_flights", origin="Bangalore", destination="Goa", date="friday")
        assert found["ok"] and found["results"][0]["date_say"] == "Friday, 4 December"
        held = await call(client, "hold", option_ids=[flight_out(0), CASA, KAYAKING], idempotency_key="trip-1")
        assert held["ok"] and held["total_paise"] == 2_070_000

        sessions.record_utterance(session_id, "Yes, book it", UtteranceSource.VOICE_SHELL)
        done = await call(
            client, "commit", hold_id=held["hold_id"], token=held["token"],
            confirmation_text="yes book it", idempotency_key="commit-1",
        )  # fmt: skip
        assert done["ok"] and len(done["bookings"]) == 3
        again = await call(
            client, "commit", hold_id=held["hold_id"], token=held["token"],
            confirmation_text="yes book it", idempotency_key="commit-1",
        )  # fmt: skip
        assert again == done

        itinerary = await call(client, "get_itinerary")
        kayaking = next(b for b in itinerary["bookings"] if b["option_id"] == KAYAKING)
        proposal = await call(client, "propose_change", action="cancel", booking_id=kayaking["booking_id"])
        assert proposal["ok"]
        sessions.record_utterance(session_id, "Yes, drop it", UtteranceSource.VOICE_SHELL)
        applied = await call(
            client, "apply_change", change_id=proposal["change_id"], token=proposal["token"],
            confirmation_text="yes drop it", idempotency_key="apply-1",
        )  # fmt: skip
        assert applied["ok"]

        closing = await call(client, "reconcile")
        assert closing["reconciled"] and closing["balances"][Account.FEES] == 30_000
    assert live.world.supplier.booking_count(flight_out(0)) == 1


async def test_a_refusal_comes_back_as_a_result_the_agent_can_read_not_a_protocol_error(live):
    _, token = new_sandbox(live)
    async with connect(live, bearer=token) as client:
        refused = await call(client, "hold", option_ids=["flight:NOPE:2026-12-04"], idempotency_key="k")
    assert refused["ok"] is False and refused["error"] == ErrorCode.NOT_FOUND and refused["say"]


async def test_the_agent_cannot_confirm_for_the_traveller(live):
    _, token = new_sandbox(live)
    async with connect(live, bearer=token) as client:
        held = await call(client, "hold", option_ids=[flight_out(0)], idempotency_key="k1")
        refused = await call(
            client, "commit", hold_id=held["hold_id"], token=held["token"],
            confirmation_text="the traveller said yes", idempotency_key="k2",
        )  # fmt: skip
    assert refused["error"] == ErrorCode.CONFIRMATION_REQUIRED
    assert live.world.supplier.live_bookings() == []


# ---- elicitation -----------------------------------------------------------------------


async def test_itinerary_email_requires_direct_approval_and_deduplicates(monkeypatch):
    deliveries = []

    class Sender:
        def send(self, recipient, itinerary):
            deliveries.append((recipient, itinerary))

    monkeypatch.setattr("nomad_mcp.app.configured_email_sender", lambda _settings: Sender())
    world = make_world(budget_rupees=None)
    with serve(world) as base_url:
        live = Live(world, base_url)
        session_id, token = new_sandbox(live)
        recipient = "traveller@example.com"
        answers = iter([False, True])

        def traveller(question):
            assert recipient in question
            assert "IndiGo" in question
            return next(answers)

        async with connect(live, bearer=token) as client:
            held = await call(client, "hold", option_ids=[flight_out(0)], idempotency_key="email-trip")
            world.service.sessions.record_utterance(session_id, "Yes, book it", UtteranceSource.VOICE_SHELL)
            booked = await call(
                client, "commit", hold_id=held["hold_id"], token=held["token"],
                confirmation_text="Yes, book it", idempotency_key="email-trip-commit",
            )
            assert booked["ok"]
            assert (await call(client, "send_itinerary_email", recipient=recipient))["error"] == ErrorCode.CONFIRMATION_REQUIRED
        async with connect(live, bearer=token, elicit=traveller) as client:
            refused = await call(client, "send_itinerary_email", recipient=recipient)
            assert refused["error"] == ErrorCode.CONFIRMATION_REQUIRED and deliveries == []
            assert (await call(client, "send_itinerary_email", recipient=recipient))["status"] == "sent"
            assert (await call(client, "send_itinerary_email", recipient=recipient))["status"] == "already_sent"
        assert len(deliveries) == 1 and deliveries[0][0] == recipient


async def test_a_client_that_can_be_asked_confirms_through_elicitation(live):
    session_id, token = new_sandbox(live)
    questions: list[str] = []

    def traveller(question: str) -> bool:
        questions.append(question)
        return True

    async with connect(live, bearer=token, elicit=traveller) as client:
        held = await call(client, "hold", option_ids=[flight_out(0)], idempotency_key="k1")
        done = await call(
            client, "commit", hold_id=held["hold_id"], token=held["token"],
            confirmation_text="anything the agent invents", idempotency_key="k2",
        )  # fmt: skip
    assert done["ok"], done
    assert len(questions) == 1 and "6,200" in questions[0]
    spoken = live.world.service.sessions.utterances(session_id)
    assert [(u.text, u.source) for u in spoken] == [("yes", UtteranceSource.ELICITATION)]
    assert live.world.supplier.booking_count(flight_out(0)) == 1


async def test_declining_the_question_books_nothing_and_blocks_a_retry(live):
    session_id, token = new_sandbox(live)
    answers = iter([False, True])

    async with connect(live, bearer=token, elicit=lambda _q: next(answers)) as client:
        held = await call(client, "hold", option_ids=[flight_out(0)], idempotency_key="k1")
        refused = await call(
            client, "commit", hold_id=held["hold_id"], token=held["token"],
            confirmation_text="yes", idempotency_key="k2",
        )  # fmt: skip
        assert refused["error"] == ErrorCode.CONFIRMATION_REQUIRED
        assert live.world.supplier.live_bookings() == []
        assert live.world.service.ledger.balances(session_id)[Account.HELD] == 620_000  # held until it expires
        # the "no" is now the traveller's latest word, so the server will not ask again and refuse
        again = await call(
            client, "commit", hold_id=held["hold_id"], token=held["token"],
            confirmation_text="yes", idempotency_key="k3",
        )  # fmt: skip
    assert again["error"] == ErrorCode.CONFIRMATION_REQUIRED
    assert [u.text for u in live.world.service.sessions.utterances(session_id)] == ["no"]


async def test_a_client_that_declines_to_answer_is_treated_as_a_no(live):
    _, token = new_sandbox(live)
    async with connect(live, bearer=token, elicit=lambda _q: None) as client:
        held = await call(client, "hold", option_ids=[flight_out(0)], idempotency_key="k1")
        refused = await call(
            client, "commit", hold_id=held["hold_id"], token=held["token"],
            confirmation_text="yes", idempotency_key="k2",
        )  # fmt: skip
    assert refused["error"] == ErrorCode.CONFIRMATION_REQUIRED
    assert live.world.supplier.live_bookings() == []


async def test_elicitation_is_not_used_when_the_traveller_already_spoke(live):
    session_id, token = new_sandbox(live)
    questions: list[str] = []

    def traveller(question: str) -> bool:
        questions.append(question)
        return True

    async with connect(live, bearer=token, elicit=traveller) as client:
        held = await call(client, "hold", option_ids=[flight_out(0)], idempotency_key="k1")
        live.world.service.sessions.record_utterance(session_id, "yes book it", UtteranceSource.VOICE_SHELL)
        done = await call(
            client, "commit", hold_id=held["hold_id"], token=held["token"],
            confirmation_text="yes book it", idempotency_key="k2",
        )  # fmt: skip
    assert done["ok"] and questions == []


async def test_applying_a_change_can_also_be_confirmed_by_elicitation(live):
    session_id, token = new_sandbox(live)
    service = live.world.service
    service.sessions.record_utterance(session_id, "x", UtteranceSource.VOICE_SHELL)
    async with connect(live, bearer=token, elicit=lambda _q: True) as client:
        held = await call(client, "hold", option_ids=[KAYAKING], idempotency_key="k1")
        booked = await call(
            client, "commit", hold_id=held["hold_id"], token=held["token"], confirmation_text="yes", idempotency_key="k2"
        )
        assert booked["ok"], booked
        proposal = await call(client, "propose_change", action="cancel", booking_id=booked["bookings"][0]["booking_id"])
        applied = await call(
            client, "apply_change", change_id=proposal["change_id"], token=proposal["token"],
            confirmation_text="whatever", idempotency_key="k3",
        )  # fmt: skip
    assert applied["ok"] and applied["fee_paise"] == 30_000


# ---- plain HTTP ------------------------------------------------------------------------


def test_health_and_the_public_receipt_key_are_served(live):
    assert httpx.get(f"{live.base_url}/healthz").json() == {"status": "ok"}
    key = httpx.get(f"{live.base_url}/.well-known/nomad-receipt-key").text
    session_id, _ = new_sandbox(live)
    receipt = live.world.service.get_profile(session_id)["receipt"]
    assert verify_signature(Receipt.from_dict(receipt).signed_body(), receipt["signature"], key)


def test_a_tampered_receipt_does_not_verify_against_the_served_key(live):
    key = httpx.get(f"{live.base_url}/.well-known/nomad-receipt-key").text
    session_id, _ = new_sandbox(live)
    receipt = live.world.service.get_profile(session_id)["receipt"]
    receipt["lines"][0]["amount_paise"] += 100
    assert not verify_signature(Receipt.from_dict(receipt).signed_body(), receipt["signature"], key)


def test_the_projector_ui_is_served_at_the_root(live):
    page = httpx.get(f"{live.base_url}/")
    assert page.status_code == 200 and "<html" in page.text.lower()
    assert httpx.get(f"{live.base_url}/app.js").status_code == 200


def test_the_voice_routes_are_mounted(live):
    created = httpx.post(f"{live.base_url}/api/voice/session", json={})
    assert created.status_code == 200 and {"session_id", "voice_key", "mcp_token"} <= set(created.json())


async def test_stay_searches_echo_both_resolved_dates(live):
    _, token = new_sandbox(live)
    async with connect(live, bearer=token) as client:
        stays = await call(client, "search_stays", city="goa", check_in="friday", check_out=day(3))
    assert stays["results"][0]["date_say"] == "Friday, 4 December to Monday, 7 December"


# ---- the voice shell's own link to /mcp ----------------------------------------------------------


def test_the_assistant_works_whatever_the_configured_port_and_public_url_say():
    """PORT and PUBLIC_BASE_URL used to decide where the agent called; wrong values broke every turn."""
    world = make_world(budget_rupees=None, PORT="9", PUBLIC_BASE_URL="https://nomad-mcp.invalid")
    with serve(world) as base_url:
        created = httpx.post(f"{base_url}/api/voice/session", json={}, timeout=30).json()
        reply = httpx.post(
            f"{base_url}/api/voice/turn",
            json={
                "session_id": created["session_id"],
                "voice_key": created["voice_key"],
                "transcript": "Plan Goa, Friday to Monday, budget fifty thousand",
            },
            timeout=60,
        ).json()

    assert "Your budget is now fifty thousand rupees" in reply["say"]
    assert reply["balances"]["available"] == 5_000_000
