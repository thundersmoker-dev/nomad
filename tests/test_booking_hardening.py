"""Guards added after review: each test fails when its guard is deleted.

Themes: nothing books twice, a failed swap is reported and closed, books match what the supplier
did, the budget is the traveller's, one yes confirms one action, changing your mind is free.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from booking_harness import CASA, FRIDAY, KAYAKING, SEA_BREEZE, World, flight_out, make_world

from nomad_mcp.booking import MAX_BUDGET_PAISE, BookingService
from nomad_mcp.constants import Account, Action, ErrorCode, Status
from nomad_mcp.suppliers import SimulatedSupplier
from nomad_mcp.suppliers.base import SupplierError
from nomad_mcp.voice.checker import check

DEPARTURE = flight_out(0)  # IndiGo 6E 512, 6,200; change fee 700, cancel fee 1,500
SATURDAY_FLIGHT = flight_out(1)  # 7,000


def paise(rupees: int) -> int:
    return rupees * 100


def error_of(response: dict) -> str:
    assert response["ok"] is False, response
    return response["error"]


def assert_speakable(world: World, response: dict) -> None:
    assert check(response["say"], world.service.receipts.amounts(world.session_id)).ok, response["say"]


def assert_books_balance(world: World) -> None:
    assert sum(world.balances().values()) == world.service.ledger.budget(world.session_id)


def commit(world: World, held: dict, words: str = "yes book it") -> dict:
    return world.service.commit(world.session_id, held["hold_id"], held["token"], words, world.key())


@pytest.fixture
def world() -> World:
    return make_world()


@pytest.fixture
def booked(world) -> World:
    world.hold_and_commit(DEPARTURE, CASA, KAYAKING)
    return world


@pytest.fixture
def rich() -> World:
    """Enough budget to hold the replacement hotel while the first one is still booked."""
    world = make_world(budget_rupees=80_000)
    world.hold_and_commit(DEPARTURE, CASA, KAYAKING)
    return world


# ---- nothing is booked twice ----------------------------------------------------------------


class TestNoDuplicateBookings:
    def test_two_holds_on_the_same_option_are_one_hold_the_second_replacing_the_first(self, world):
        first = world.hold(KAYAKING)
        second = world.hold(KAYAKING)

        assert second["ok"]
        assert world.rupees()[Account.HELD] == 2_500  # locked once, not twice
        world.traveller_says("yes book it")
        assert error_of(commit(world, first)) == ErrorCode.TOKEN_INVALID
        assert commit(world, second)["ok"]
        assert world.supplier.booking_count(KAYAKING) == 1
        assert world.rupees()[Account.COMMITTED] == 2_500

    def test_a_hold_whose_option_was_booked_by_a_swap_in_the_meantime_is_voided_not_double_booked(
        self, rich, monkeypatch
    ):
        booked = rich
        # The several-waiting-actions guard would stop this first; the already-booked check is the second wall.
        monkeypatch.setattr(BookingService, "_refuse_if_other_actions_wait", lambda *args: None)
        held = booked.hold(SEA_BREEZE)
        swap = booked.propose(Action.REPLACE, booked.booking_id(CASA), new_option_id=SEA_BREEZE)
        assert swap["ok"], swap
        booked.traveller_says("yes do it")
        assert booked.service.apply_change(booked.session_id, swap["change_id"], swap["token"], "yes do it", booked.key())["ok"]

        booked.traveller_says("yes do it")  # the first yes was spent on the swap

        refused = commit(booked, held, "yes do it")

        assert error_of(refused) == ErrorCode.BAD_INPUT
        assert booked.supplier.booking_count(SEA_BREEZE) == 1
        assert booked.rupees()[Account.HELD] == 0  # the hold's money is back
        assert_books_balance(booked)

    def test_a_swap_whose_new_option_was_booked_directly_in_the_meantime_is_voided(self, rich, monkeypatch):
        booked = rich
        monkeypatch.setattr(BookingService, "_refuse_if_other_actions_wait", lambda *args: None)
        swap = booked.propose(Action.REPLACE, booked.booking_id(CASA), new_option_id=SEA_BREEZE)
        booked.hold_and_commit(SEA_BREEZE)
        booked.traveller_says("yes make it")

        refused = booked.service.apply_change(
            booked.session_id, swap["change_id"], swap["token"], "yes make it", booked.key()
        )

        assert error_of(refused) == ErrorCode.BAD_INPUT
        assert booked.supplier.booking_count(SEA_BREEZE) == 1 and booked.supplier.booking_count(CASA) == 1
        assert booked.rupees()[Account.HELD] == 0  # the swap's held price is back
        assert booked.rupees()[Account.COMMITTED] == 6_200 + 12_000 + 2_500 + 16_500
        assert_books_balance(booked)


# ---- a swap whose old booking cannot be cancelled -----------------------------------------------


class TestFailedSwap:
    def flight_swap(self, booked) -> dict:
        return booked.propose(Action.REPLACE, booked.booking_id(DEPARTURE), new_option_id=SATURDAY_FLIGHT)

    def test_the_fee_for_undoing_the_new_flight_is_booked_and_reported_with_a_receipt(self, booked):
        proposal = self.flight_swap(booked)
        booked.supplier.fail_next_cancel(after=0)  # the OLD flight will not cancel; the undo will
        booked.traveller_says("yes do it")

        failed = booked.service.apply_change(
            booked.session_id, proposal["change_id"], proposal["token"], "yes do it", booked.key()
        )

        assert error_of(failed) == ErrorCode.SUPPLIER_ERROR
        assert failed["fee_paise"] == paise(1_500) and failed["receipt"]["lines"][0]["amount_paise"] == paise(1_500)
        assert "fee" in failed["say"] and "original booking stands" in failed["say"]
        assert_speakable(booked, failed)
        assert booked.rupees()[Account.FEES] == 1_500 and booked.rupees()[Account.REFUND_PENDING] == 5_500
        assert booked.supplier.booking_count(DEPARTURE) == 1 and booked.supplier.booking_count(SATURDAY_FLIGHT) == 0
        assert_books_balance(booked)

    def test_the_proposal_is_closed_so_a_retry_cannot_find_a_phantom_price_change(self, booked):
        proposal = self.flight_swap(booked)
        booked.supplier.fail_next_cancel(after=0)
        booked.traveller_says("yes do it")
        booked.service.apply_change(booked.session_id, proposal["change_id"], proposal["token"], "yes do it", booked.key())
        held_after_failure = booked.rupees()[Account.HELD]

        booked.traveller_says("yes do it")
        retry = booked.service.apply_change(
            booked.session_id, proposal["change_id"], proposal["token"], "yes do it", booked.key()
        )

        assert error_of(retry) == ErrorCode.TOKEN_INVALID  # not PRICE_CHANGED "from zero rupees"
        assert held_after_failure == 0 and booked.rupees()[Account.HELD] == 0
        status = booked.service._conn.execute("SELECT status FROM changes WHERE id = ?", (proposal["change_id"],)).fetchone()
        assert status["status"] == Status.VOIDED

    def test_when_even_the_undo_fails_both_bookings_are_reported_as_standing(self, booked, monkeypatch):
        proposal = self.flight_swap(booked)
        booked.traveller_says("yes do it")

        def refuse(*_args, **_kwargs):
            raise SupplierError("supplier is down")

        monkeypatch.setattr(booked.supplier, "cancel", refuse)
        failed = booked.service.apply_change(
            booked.session_id, proposal["change_id"], proposal["token"], "yes do it", booked.key()
        )

        assert error_of(failed) == ErrorCode.SUPPLIER_ERROR
        assert failed["still_booked_option_ids"] == [SATURDAY_FLIGHT]
        assert "both are booked" in failed["say"]
        assert booked.supplier.booking_count(DEPARTURE) == 1 and booked.supplier.booking_count(SATURDAY_FLIGHT) == 1
        assert booked.rupees()[Account.COMMITTED] == 6_200 + 12_000 + 2_500 + 7_000
        assert_books_balance(booked)


# ---- the books say what the supplier did --------------------------------------------------------


class ChargesMoreThanQuoted(SimulatedSupplier):
    """A supplier whose swap cancellation costs 100 rupees more than the quoted change fee."""

    def cancel(self, booking, nights=None, *, as_change=False):
        outcome = super().cancel(booking, nights, as_change=as_change)
        if not as_change:
            return outcome
        extra = paise(100)
        self._owe_refund(booking.supplier_ref, -extra)
        return {"fee_paise": outcome["fee_paise"] + extra, "refund_paise": outcome["refund_paise"] - extra}


class TestBooksMatchTheSupplier:
    def test_a_swap_is_cancelled_with_the_change_fee_not_the_cancel_fee(self, booked):
        old_ref = booked.service.supplier_ref_for(booked.session_id, booked.booking_id(DEPARTURE))
        proposal = booked.propose(Action.REPLACE, booked.booking_id(DEPARTURE), new_option_id=SATURDAY_FLIGHT)
        booked.apply(proposal)

        assert booked.rupees()[Account.FEES] == 700 and booked.rupees()[Account.REFUND_PENDING] == 5_500
        assert booked.supplier.pay_refund(old_ref) == paise(5_500)  # what the supplier will pay is what the books wait for

    def test_the_ledger_records_what_the_supplier_charged_even_when_it_differs_from_the_quote(self):
        world = make_world(supplier=ChargesMoreThanQuoted(anchor=FRIDAY))
        world.hold_and_commit(DEPARTURE)
        old_booking = world.booking_id(DEPARTURE)
        proposal = world.propose(Action.REPLACE, old_booking, new_option_id=SATURDAY_FLIGHT)

        applied = world.apply(proposal)

        assert applied["ok"] and applied["fee_paise"] == paise(800)
        assert world.rupees()[Account.FEES] == 800 and world.rupees()[Account.REFUND_PENDING] == 5_400
        assert_speakable(world, applied)
        assert_books_balance(world)
        ref = world.service.supplier_ref_for(world.session_id, old_booking)
        paid = world.supplier.pay_refund(ref)
        assert world.service.confirm_refund(world.session_id, old_booking, paid) == paise(5_400)

    def test_the_supplier_ref_of_an_unknown_booking_is_refused(self, world):
        with pytest.raises(ValueError):
            world.service.supplier_ref_for(world.session_id, "bk-none")


# ---- expired holds no longer mislead ------------------------------------------------------------


class TestExpiryIsNoticedEverywhere:
    @pytest.fixture
    def lapsed(self) -> World:
        world = make_world(budget_rupees=13_000)
        assert world.hold(CASA)["ok"]  # 12,000 of 13,000 held
        world.clock.advance(timedelta(minutes=11))
        return world

    def test_recommend_does_not_call_a_lapsed_hold_spent_money(self, lapsed):
        ranked = lapsed.service.recommend(lapsed.session_id, [CASA])

        assert ranked["ok"] and ranked["ranked"][0]["shortfall_paise"] == 0
        assert "more than you have left" not in ranked["say"]

    def test_get_profile_reports_the_money_that_came_back(self, lapsed):
        assert lapsed.service.get_profile(lapsed.session_id)["spendable_paise"] == paise(13_000)

    def test_the_projector_snapshot_sweeps_before_the_balances_are_read(self, lapsed):
        lapsed.service.itinerary_snapshot(lapsed.session_id)

        assert lapsed.rupees()[Account.HELD] == 0


# ---- the budget belongs to the traveller --------------------------------------------------------


class TestBudgetIsSpokenNotInvented:
    def test_an_agent_cannot_raise_the_budget_to_a_figure_the_traveller_never_said(self, world):
        world.traveller_says("book the seven ten flight")

        refused = world.service.update_profile(world.session_id, budget_inr=10_000_000)

        assert error_of(refused) == ErrorCode.CONFIRMATION_REQUIRED
        assert world.service.ledger.budget(world.session_id) == paise(50_000)
        assert "you have just said" in refused["say"]

    @pytest.mark.parametrize(
        "words, budget",
        [
            ("make my budget sixty thousand", 60_000),
            ("my budget is 60,000 rupees", 60_000),
            ("let's say 60k", 60_000),
            ("a budget of one lakh", 100_000),
            ("budget 75000 please", 75_000),
        ],
    )
    def test_an_amount_the_traveller_said_in_any_form_is_accepted(self, world, words, budget):
        world.traveller_says(words)

        assert world.service.update_profile(world.session_id, budget_inr=budget)["ok"]
        assert world.service.ledger.budget(world.session_id) == paise(budget)

    def test_an_old_remark_does_not_license_a_budget_change_later(self, world):
        world.traveller_says("make my budget sixty thousand")
        for filler in ("hmm", "okay then", "and the hotel", "what else"):
            world.traveller_says(filler)

        assert error_of(world.service.update_profile(world.session_id, budget_inr=60_000)) == ErrorCode.CONFIRMATION_REQUIRED

    def test_a_client_with_no_voice_shell_may_set_its_first_budget_but_not_change_it(self):
        world = make_world(budget_rupees=None)

        assert world.service.update_profile(world.session_id, budget_inr=50_000)["ok"]
        assert error_of(world.service.update_profile(world.session_id, budget_inr=90_000)) == ErrorCode.CONFIRMATION_REQUIRED

    def test_unverified_mode_leaves_the_budget_to_the_client(self):
        world = make_world(ALLOW_UNVERIFIED_CONFIRMATION="true")

        assert world.service.update_profile(world.session_id, budget_inr=90_000)["ok"]

    @pytest.mark.parametrize("absurd", [10**30, (MAX_BUDGET_PAISE // 100) + 1])
    def test_an_absurd_budget_is_bad_input_not_a_crash(self, world, absurd):
        world.traveller_says(f"my budget is {absurd}")

        assert error_of(world.service.update_profile(world.session_id, budget_inr=absurd)) == ErrorCode.BAD_INPUT
        assert world.service.ledger.budget(world.session_id) == paise(50_000)


# ---- one yes, one action ------------------------------------------------------------------------


class TestOneYesOneAction:
    def test_the_yes_that_confirmed_a_hold_is_marked_spent(self, world):
        world.hold_and_commit(DEPARTURE)

        spent = world.service.sessions.utterances(world.session_id)[-1]

        assert spent.used_by is not None and spent.used_by.startswith("hold-")

    def test_a_spent_yes_cannot_confirm_a_second_action(self, world):
        first = world.hold(DEPARTURE)
        world.traveller_says("yes book it")
        assert commit(world, first)["ok"]
        second = world.hold(KAYAKING)  # made after the yes, so it needs a fresh one anyway

        assert error_of(commit(world, second)) == ErrorCode.CONFIRMATION_REQUIRED

    def test_with_two_actions_waiting_a_yes_confirms_neither(self, world):
        flight, extra = world.hold(DEPARTURE), world.hold(KAYAKING)  # the second could be an injected agent's
        world.traveller_says("yes book it")

        refused = commit(world, flight)

        assert error_of(refused) == ErrorCode.CONFIRMATION_REQUIRED
        assert "more than one thing waiting" in refused["say"]
        assert world.supplier.live_bookings() == []
        assert error_of(commit(world, extra)) == ErrorCode.CONFIRMATION_REQUIRED

    def test_saying_no_clears_everything_that_was_waiting_so_the_traveller_can_start_over(self, world):
        flight, extra = world.hold(DEPARTURE), world.hold(KAYAKING)
        world.traveller_says("no, just the flight")

        world.service.get_itinerary(world.session_id)

        assert world.rupees()[Account.HELD] == 0
        assert error_of(commit(world, flight)) in (ErrorCode.TOKEN_INVALID, ErrorCode.CONFIRMATION_REQUIRED)
        again = world.hold(DEPARTURE)
        world.traveller_says("yes book it")
        assert commit(world, again)["ok"] and extra["ok"]

    @pytest.mark.parametrize(
        "words",
        ["yes, show me beach hotels too", "yes but make it cheaper", "yes and also book a cab", "I won't book it", "I can't do it"],
    )
    def test_a_yes_with_something_else_in_it_confirms_nothing(self, world, words):
        held = world.hold(DEPARTURE)
        world.traveller_says(words)

        refused = commit(world, held, words)

        assert error_of(refused) == ErrorCode.CONFIRMATION_REQUIRED
        assert world.supplier.live_bookings() == []

    def test_cancel_it_never_confirms_a_booking(self, rich):
        held = rich.hold(SEA_BREEZE)
        rich.traveller_says("cancel it")

        assert error_of(commit(rich, held, "cancel it")) == ErrorCode.CONFIRMATION_REQUIRED
        assert rich.supplier.booking_count(SEA_BREEZE) == 0

    def test_cancel_it_confirms_a_cancellation(self, booked):
        proposal = booked.propose(Action.CANCEL, booked.booking_id(KAYAKING))
        booked.traveller_says("cancel it")

        applied = booked.service.apply_change(
            booked.session_id, proposal["change_id"], proposal["token"], "cancel it", booked.key()
        )

        assert applied["ok"] and booked.supplier.booking_count(KAYAKING) == 0


# ---- changing your mind -------------------------------------------------------------------------


class TestChangingYourMind:
    def test_declining_then_asking_for_the_same_swap_again_works(self, booked):
        casa = booked.booking_id(CASA)
        assert booked.propose(Action.REPLACE, casa, new_option_id=SEA_BREEZE)["ok"]
        booked.traveller_says("no, keep it")

        again = booked.propose(Action.REPLACE, casa, new_option_id=SEA_BREEZE)

        assert again["ok"], again  # used to fail: the first proposal still held the money
        assert booked.rupees()[Account.HELD] == 16_500
        booked.traveller_says("yes do it")
        assert booked.service.apply_change(booked.session_id, again["change_id"], again["token"], "yes do it", booked.key())["ok"]

    def test_a_declined_hold_gives_its_money_back_at_once(self, world):
        world.hold(DEPARTURE)
        world.traveller_says("no thanks")

        world.service.get_profile(world.session_id)

        assert world.rupees()[Account.HELD] == 0

    def test_a_wait_after_the_quote_releases_it_and_a_new_quote_can_follow(self, world):
        world.hold(DEPARTURE)
        world.traveller_says("wait, not yet")
        world.service.itinerary_snapshot(world.session_id)

        assert world.rupees()[Account.HELD] == 0
        assert world.hold(DEPARTURE)["ok"]

    def test_words_that_are_not_a_refusal_leave_a_quote_standing(self, world):
        world.hold(DEPARTURE)
        world.traveller_says("how long is the flight")

        world.service.get_itinerary(world.session_id)

        assert world.rupees()[Account.HELD] == 6_200

    def test_a_decline_only_reaches_what_was_quoted_before_it(self, world):
        world.traveller_says("no")
        world.hold(DEPARTURE)  # quoted after the refusal: for the next thing the traveller asks

        world.service.get_itinerary(world.session_id)

        assert world.rupees()[Account.HELD] == 6_200
