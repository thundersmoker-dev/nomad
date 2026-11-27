"""SPEC section 0, cell for cell: the ten-minute trip a judge plans out loud, changes twice and cancels."""

from __future__ import annotations

from booking_harness import CASA, KAYAKING, SEA_BREEZE, World, day, flight_out, make_world

from nomad_mcp.constants import Account, Action
from nomad_mcp.voice.checker import check

KNOCK_ON_SAY = (
    "Moving the flight to Saturday leaves Friday's hotel night unused. "
    "Cancel it for an eight hundred rupee fee, or keep it?"
)
CLOSING_SAY = (
    "Eighteen thousand rupees committed, two thousand three hundred rupees in fees, "
    "twenty-three thousand nine hundred rupees on its way back, five thousand eight hundred "
    "rupees unspent. That's your fifty thousand rupees."
)
ACCOUNT_ORDER = (
    Account.AVAILABLE, Account.HELD, Account.COMMITTED, Account.FEES, Account.REFUND_PENDING, Account.REFUNDED,
)  # fmt: skip


def row(world: World) -> tuple[int, ...]:
    """The six accounts in rupees, in the column order of the SPEC table."""
    rupees = world.rupees()
    return tuple(rupees[account] for account in ACCOUNT_ORDER)


def assert_balanced(world: World) -> None:
    assert sum(row(world)) == 50_000


def test_the_whole_finale_matches_the_spec_table_cell_for_cell():
    world = make_world()
    service, session_id = world.service, world.session_id

    # Step 0: "Plan Goa, Friday to Monday, budget fifty thousand"
    assert row(world) == (50_000, 0, 0, 0, 0, 0)
    assert service.search_flights(session_id, "Bangalore", "Goa", "friday")["ok"]

    # Step 1: flight + Casa Calangute + kayaking in one all-or-nothing hold
    world.traveller_says("book the 7:10 flight, Casa Calangute and the kayaking")
    held = world.hold(flight_out(0), CASA, KAYAKING)
    assert held["ok"], held
    assert row(world) == (29_300, 20_700, 0, 0, 0, 0)
    world.traveller_says("yes, book it")
    committed = service.commit(session_id, held["hold_id"], held["token"], "yes book it", world.key())
    assert committed["ok"], committed
    assert row(world) == (29_300, 0, 20_700, 0, 0, 0)
    flight_id, casa_id, kayak_id = (world.booking_id(o) for o in (flight_out(0), CASA, KAYAKING))

    # Step 2: "Make it the beach-facing hotel" (Casa fee 500, refund 11,500)
    proposal = world.propose(Action.REPLACE, casa_id, new_option_id=SEA_BREEZE)
    assert proposal["ok"], proposal
    assert [(d["kind"], d["fee_paise"], d["refund_paise"]) for d in proposal["diff"]] == [
        ("cancel", 50_000, 1_150_000),
        ("book", 0, 0),
    ]
    applied = world.apply(proposal, "yes make it that one")
    assert applied["ok"], applied
    assert row(world) == (12_800, 0, 25_200, 500, 11_500, 0)
    sea_breeze_id = applied["new_booking"]["booking_id"]
    assert applied["follow_ups"] == []

    # Step 3: "Move my flight to Saturday" (old ticket fee 700)
    proposal = world.propose(Action.REPLACE, flight_id, new_option_id=flight_out(1))
    assert proposal["ok"], proposal
    assert [k["rule"] for k in proposal["knock_ons"]] == ["stay_nights_match_flights"]
    applied = world.apply(proposal, "yes move it")
    assert applied["ok"], applied
    assert row(world) == (5_800, 0, 26_000, 1_200, 17_000, 0)

    # Step 4: the server's knock-on, then "Cancel it"
    assert len(applied["follow_ups"]) == 1
    knock_on = applied["follow_ups"][0]
    assert knock_on["say"] == KNOCK_ON_SAY
    assert knock_on["say"] in applied["say"]
    assert [(d["fee_paise"], d["amount_paise"], d["nights"]) for d in knock_on["diff"]] == [
        (80_000, 550_000, [day(0)])
    ]
    applied = world.apply(knock_on, "Cancel it")
    assert applied["ok"], applied
    assert applied["follow_ups"] == []
    assert row(world) == (5_800, 0, 20_500, 2_000, 21_700, 0)

    # Step 5: "Drop the kayaking" (fee 300)
    proposal = world.propose(Action.CANCEL, kayak_id)
    assert proposal["ok"], proposal
    applied = world.apply(proposal, "yes drop it")
    assert applied["ok"], applied
    assert row(world) == (5_800, 0, 18_000, 2_300, 23_900, 0)

    # The closing statement and the proof that every rupee reconciles
    closing = service.reconcile(session_id)
    assert closing["say"] == CLOSING_SAY
    assert closing["reconciled"] and closing["sum_paise"] == closing["budget_paise"] == 5_000_000
    assert_balanced(world)
    assert sea_breeze_id in {b["booking_id"] for b in closing["bookings"]}


def test_everything_spoken_along_the_way_is_backed_by_a_receipt():
    world = make_world()
    world.hold_and_commit(flight_out(0), CASA, KAYAKING)
    spoken = [world.service.reconcile(world.session_id)["say"]]
    proposal = world.propose(Action.REPLACE, world.booking_id(CASA), new_option_id=SEA_BREEZE)
    spoken += [proposal["say"], world.apply(proposal)["say"]]
    proposal = world.propose(Action.REPLACE, world.booking_id(flight_out(0)), new_option_id=flight_out(1))
    applied = world.apply(proposal)
    spoken += [proposal["say"], applied["say"], applied["follow_ups"][0]["say"]]
    spoken.append(world.service.get_itinerary(world.session_id)["say"])
    assert_balanced(world)

    allowed = world.service.receipts.amounts(world.session_id)
    for sentence in spoken:
        assert check(sentence, allowed).ok, sentence
