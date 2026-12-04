"""BookingService behaviour: every guard has a test that fails when the guard is removed."""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from booking_harness import (
    CASA,
    KAYAKING,
    SEA_BREEZE,
    World,
    day,
    flight_back,
    flight_out,
    make_world,
    stay,
)

from nomad_mcp.booking import BookingService, resolve_date
from nomad_mcp.constants import Account, Action, Confirmation, ErrorCode, EventKind, Status
from nomad_mcp.db import from_iso
from nomad_mcp.voice.checker import check

DEPARTURE = flight_out(0)  # IndiGo 6E 512, 6,200
LEG_ONE = f"flight:6E7101:{day(0)}"  # BLR to HYD, 3,100
LEG_TWO = f"flight:6E7202:{day(0)}"  # HYD to DEL, 4,500, a legal 60 minute connection
ILLEGAL_LEG_TWO = f"flight:AI9333:{day(0)}"  # HYD to DEL leaving 35 minutes after arrival
TAJ = stay("taj-fort-aguada")  # 42,000 for three nights


@pytest.fixture
def world() -> World:
    return make_world()


def paise(rupees: int) -> int:
    return rupees * 100


def error_of(response: dict) -> str:
    assert response["ok"] is False, response
    return response["error"]


def total_of(world: World) -> int:
    return sum(world.balances().values())


def assert_books_balance(world: World) -> None:
    assert total_of(world) == world.service.ledger.budget(world.session_id)


def assert_speakable(world: World, response: dict) -> None:
    """Every amount in the sentence an agent will speak must be backed by a signed receipt."""
    allowed = world.service.receipts.amounts(world.session_id)
    assert check(response["say"], allowed).ok, response["say"]


# ---- dates -----------------------------------------------------------------------------


class TestResolveDate:
    TODAY = date(2026, 12, 4)  # a Friday

    def test_a_weekday_name_is_the_next_one_strictly_after_today(self):
        assert resolve_date("friday", self.TODAY, "d") == date(2026, 12, 11)
        assert resolve_date("monday", self.TODAY, "d") == date(2026, 12, 7)

    @pytest.mark.parametrize(
        ("text", "expected"),
        [("today", date(2026, 12, 4)), ("Tomorrow", date(2026, 12, 5)), ("next friday", date(2026, 12, 11)),
         ("2027-01-02", date(2027, 1, 2))],
    )  # fmt: skip
    def test_other_forms(self, text, expected):
        assert resolve_date(text, self.TODAY, "d") == expected

    @pytest.mark.parametrize("bad", ["", "  ", "someday", "2026-13-40", None, 20261204])
    def test_garbage_is_refused(self, bad):
        with pytest.raises(ValueError):
            resolve_date(bad, self.TODAY, "d")


# ---- search ----------------------------------------------------------------------------


class TestSearch:
    def test_flights_echo_the_resolved_date_and_carry_a_receipt(self, world):
        found = world.service.search_flights(world.session_id, "Bangalore", "Goa", "friday")
        assert found["ok"] and found["count"] == 3
        assert found["results"][0]["date_say"] == "Friday, 4 December"
        options = found["results"][0]["options"]
        assert options[0]["price_paise"] == min(o["price_paise"] for o in options)
        assert "Friday, 4 December" in found["say"]
        assert_speakable(world, found)

    def test_a_return_date_searches_the_way_back_too(self, world):
        found = world.service.search_flights(world.session_id, "BLR", "GOI", "friday", return_date="monday")
        assert [r["date"] for r in found["results"]] == [day(0), day(3)]
        assert found["results"][1]["options"][0]["details"]["origin"] == "GOI"

    def test_time_of_day_filters(self, world):
        found = world.service.search_flights(world.session_id, "BLR", "GOI", "friday", time_of_day="morning")
        assert {o["details"]["flight_no"] for o in found["results"][0]["options"]} == {"6E 512", "AI 567"}

    def test_an_empty_result_is_ok_with_nothing_to_quote(self, world):
        found = world.service.search_flights(world.session_id, "BLR", "GOI", "2030-01-01")
        assert found["ok"] and found["count"] == 0 and found["receipt"] is None

    @pytest.mark.parametrize(
        "arguments",
        [{"origin": "Atlantis", "destination": "Goa", "date": "friday"},
         {"origin": "BLR", "destination": "GOI", "date": "someday"},
         {"origin": "BLR", "destination": "GOI", "date": "friday", "time_of_day": "teatime"},
         {"origin": " ", "destination": "GOI", "date": "friday"}],
    )  # fmt: skip
    def test_bad_input_is_a_bad_input_error(self, world, arguments):
        assert error_of(world.service.search_flights(world.session_id, **arguments)) == ErrorCode.BAD_INPUT

    def test_stays_and_activities(self, world):
        stays = world.service.search_stays(world.session_id, "goa", "friday", "monday", beach_facing=True)
        assert [o["title"] for o in stays["results"][0]["options"]] == ["Sea Breeze Candolim", "Taj Fort Aguada"]
        activities = world.service.search_activities(world.session_id, "goa", "sunday", "sunday", query="water")
        assert {o["title"] for o in activities["results"][0]["options"]} == {"Kayaking", "Scuba diving", "Dolphin cruise"}
        assert_speakable(world, stays)

    def test_a_stay_longer_than_the_supplier_allows_is_bad_input(self, world):
        found = world.service.search_stays(world.session_id, "goa", "2026-12-04", "2027-02-04")
        assert error_of(found) == ErrorCode.BAD_INPUT

    def test_ranked_search_pages_and_explains_missing_hotel_coverage(self, world):
        search = world.service.search_flights
        page = search(world.session_id, "BLR", "GOI", "friday", limit=1, wants="cheap")
        more = search(world.session_id, "BLR", "GOI", "friday", limit=1, wants="cheap", offset=page["next_offset"])
        first = page["results"][0]["options"][0]
        second = more["results"][0]["options"][0]
        assert first["price_paise"] < second["price_paise"]
        assert len(page["receipt"]["lines"]) == 1
        assert first["title"] in page["display"]
        assert_speakable(world, more)
        missing = world.service.search_stays(world.session_id, "Udaipur", "friday", "monday")
        assert missing["count"] == 0 and "Hotels aren't available for Udaipur" in missing["say"]
        past = search(world.session_id, "BLR", "GOI", "2020-01-01")
        assert error_of(past) == ErrorCode.BAD_INPUT and "today or later" in past["say"]

    def test_recommend_skips_a_bad_id_and_signs_the_explanation(self, world):
        flights = world.service.search_flights(world.session_id, "BLR", "GOI", "friday")
        ids = [o["option_id"] for o in flights["results"][0]["options"]]
        ranked = world.service.recommend(world.session_id, [*ids, "missing-flight"], "cheap")
        assert ranked["skipped_option_ids"] == ["missing-flight"]
        assert "remaining budget" in ranked["why"] and "less than" in ranked["why"]
        assert_speakable(world, ranked)

    def test_family_activity_preferences_use_recorded_tags(self, world):
        result = world.service.search_activities(
            world.session_id, "Goa", "sunday", "sunday", wants="family friendly", limit=2,
        )
        options = result["results"][0]["options"]
        assert all("family" in o["details"]["tags"] for o in options)
        assert result["count"] > len(options) and "activities" in result["say"]


# ---- profile and recommend -------------------------------------------------------------


class TestProfile:
    def test_invalid_home_city_and_negative_budget_have_clear_errors(self, world):
        city = world.service.update_profile(world.session_id, home_city="Narnia")
        assert error_of(city) == ErrorCode.BAD_INPUT and "home city" in city["say"]
        budget = world.service.update_profile(world.session_id, budget_inr=-5000)
        assert error_of(budget) == ErrorCode.BAD_INPUT and "zero rupees or more" in budget["say"]

    def test_setting_a_budget_funds_the_session(self):
        world = make_world(budget_rupees=None)
        assert total_of(world) == 0
        update = world.service.update_profile(world.session_id, budget_inr=50_000, home_city="Bangalore")
        assert update["ok"] and update["budget_paise"] == paise(50_000)
        assert world.rupees()[Account.AVAILABLE] == 50_000
        assert_books_balance(world)

    def test_lowering_the_budget_below_what_is_unspent_is_refused(self, world):
        world.hold_and_commit(DEPARTURE, CASA, KAYAKING)  # 29,300 left
        world.traveller_says("make my budget ten thousand")
        refused = world.service.update_profile(world.session_id, budget_inr=10_000)
        assert error_of(refused) == ErrorCode.INSUFFICIENT_FUNDS
        assert world.service.ledger.budget(world.session_id) == paise(50_000)
        assert_books_balance(world)

    def test_preferences_are_validated_and_saved(self, world):
        saved = world.service.update_profile(world.session_id, preferences={"no_red_eye": True, "loyalty": {"IndiGo": "X1"}})
        assert saved["ok"] and saved["preferences"]["no_red_eye"] is True
        partial = world.service.update_profile(world.session_id, preferences={"mood": "happy", "seat": "aisle"})
        assert partial["ok"] and partial["preferences"]["seat"] == "aisle"
        assert partial["ignored_preference_keys"] == ["mood"]

    @pytest.mark.parametrize("arguments", [{}, {"budget_inr": True}, {"budget_inr": 12.5}, {"home_city": "  "}])
    def test_nonsense_is_refused(self, world, arguments):
        assert error_of(world.service.update_profile(world.session_id, **arguments)) == ErrorCode.BAD_INPUT

    def test_get_profile_quotes_the_budget(self, world):
        profile = world.service.get_profile(world.session_id)
        assert profile["budget_paise"] == paise(50_000) and profile["home_city"] == "Bangalore"
        assert_speakable(world, profile)


class TestRecommend:
    def test_the_requested_time_of_day_wins_and_the_reason_is_speakable(self, world):
        ranked = world.service.recommend(
            world.session_id, [DEPARTURE, f"flight:QP1731:{day(0)}", f"flight:AI567:{day(0)}"], wants="morning"
        )
        assert ranked["top_option_id"] == DEPARTURE
        assert [part["points"] for part in ranked["ranked"][0]["parts"]][0] == 50
        assert_speakable(world, ranked)
        for option in ranked["ranked"]:
            for part in option["parts"]:
                assert check(part["reason"], world.service.receipts.amounts(world.session_id)).ok, part

    def test_the_traveller_profile_changes_the_ranking(self, world):
        world.service.update_profile(world.session_id, preferences={"no_red_eye": True})
        ranked = world.service.recommend(world.session_id, [f"flight:QP1731:{day(0)}", DEPARTURE])
        assert ranked["ranked"][0]["option_id"] == DEPARTURE

    def test_options_over_what_is_left_stay_listed_with_the_shortfall(self):
        world = make_world(budget_rupees=20_000)
        ranked = world.service.recommend(world.session_id, [TAJ, CASA])
        taj = next(r for r in ranked["ranked"] if r["option_id"] == TAJ)
        assert taj["shortfall_paise"] == paise(22_000) and "over what's left" in taj["label"]
        assert ranked["ranked"][-1]["option_id"] == TAJ

    @pytest.mark.parametrize(
        ("option_ids", "code"),
        [([], ErrorCode.BAD_INPUT), ([DEPARTURE, DEPARTURE], ErrorCode.BAD_INPUT), (["flight:NOPE:2026-12-04"], ErrorCode.NOT_FOUND)],
    )  # fmt: skip
    def test_bad_ids(self, world, option_ids, code):
        assert error_of(world.service.recommend(world.session_id, option_ids)) == code


# ---- hold ------------------------------------------------------------------------------


class TestHold:
    def test_a_hold_reserves_the_money_and_returns_a_single_use_token(self, world):
        held = world.hold(DEPARTURE, CASA, KAYAKING)
        assert held["ok"] and held["total_paise"] == paise(20_700)
        assert held["token"] and held["hold_id"] and held["confirm_phrase"]
        assert world.rupees()[Account.HELD] == 20_700 and world.rupees()[Account.AVAILABLE] == 29_300
        row = world.service._conn.execute("SELECT token_hash FROM holds").fetchone()
        assert row["token_hash"] != held["token"]
        assert_speakable(world, held)

    def test_it_expires_ten_minutes_after_it_is_made(self, world):
        held = world.hold(DEPARTURE)
        lifetime = from_iso(held["expires_at"]) - from_iso(held["receipt"]["created_at"])
        assert timedelta(minutes=10) - timedelta(seconds=1) <= lifetime <= timedelta(minutes=10)

    def test_over_budget_is_refused_with_the_shortfall_in_a_receipt(self):
        world = make_world(budget_rupees=10_000)
        refused = world.hold(TAJ)
        assert error_of(refused) == ErrorCode.INSUFFICIENT_FUNDS
        assert refused["shortfall_paise"] == paise(32_000)
        assert world.rupees()[Account.AVAILABLE] == 10_000 and world.rupees()[Account.HELD] == 0
        assert_speakable(world, refused)

    def test_a_multi_leg_hold_is_all_or_nothing_and_its_shortfall_covers_the_whole_total(self):
        world = make_world(budget_rupees=15_000)
        postings_before = world.service._conn.execute("SELECT COUNT(*) FROM postings").fetchone()[0]
        refused = world.hold(DEPARTURE, CASA)  # the 6,200 leg fits; the 12,000 leg does not
        assert error_of(refused) == ErrorCode.INSUFFICIENT_FUNDS and refused["shortfall_paise"] == paise(3_200)
        assert "fifteen thousand rupees" in refused["say"]
        assert world.rupees()[Account.HELD] == 0 and world.rupees()[Account.AVAILABLE] == 15_000
        assert world.service._conn.execute("SELECT COUNT(*) FROM postings").fetchone()[0] == postings_before
        assert world.service._conn.execute("SELECT COUNT(*) FROM holds").fetchone()[0] == 0
        assert_speakable(world, refused)

    def test_a_hold_that_breaks_a_rule_with_no_resolution_is_refused(self, world):
        refused = world.hold(LEG_ONE, ILLEGAL_LEG_TWO)
        assert error_of(refused) == ErrorCode.RULE_VIOLATION
        assert "35 minutes" in refused["say"]
        assert world.rupees()[Account.HELD] == 0
        assert world.hold(LEG_ONE, LEG_TWO)["ok"]  # the legal 60 minute connection is fine

    def test_the_same_key_returns_the_original_hold_and_holds_nothing_twice(self, world):
        first = world.service.hold(world.session_id, [DEPARTURE, CASA], "retry-me")
        again = world.service.hold(world.session_id, [CASA, DEPARTURE], "retry-me")
        assert again == first
        assert world.rupees()[Account.HELD] == 18_200
        assert world.service._conn.execute("SELECT COUNT(*) FROM holds").fetchone()[0] == 1

    def test_a_key_cannot_be_reused_for_a_different_request(self, world):
        world.service.hold(world.session_id, [DEPARTURE], "one-key")
        other = world.service.hold(world.session_id, [CASA], "one-key")
        assert error_of(other) == ErrorCode.BAD_INPUT
        assert world.rupees()[Account.HELD] == 6_200

    def test_an_already_booked_option_is_not_booked_twice(self, world):
        world.hold_and_commit(DEPARTURE)
        assert error_of(world.hold(DEPARTURE)) == ErrorCode.BAD_INPUT

    @pytest.mark.parametrize("option_ids", [[], "flight:6E512:2026-12-04", [DEPARTURE, DEPARTURE], [""], [DEPARTURE] * 11])
    def test_bad_option_lists(self, world, option_ids):
        assert error_of(world.service.hold(world.session_id, option_ids, "k")) == ErrorCode.BAD_INPUT

    def test_unknown_options_are_not_found_and_hold_nothing(self, world):
        assert error_of(world.hold("stay:no-such-hotel:2026-12-04:2026-12-07")) == ErrorCode.NOT_FOUND
        assert world.rupees()[Account.HELD] == 0

    def test_a_missing_idempotency_key_is_refused(self, world):
        assert error_of(world.service.hold(world.session_id, [DEPARTURE], " ")) == ErrorCode.BAD_INPUT

    def test_an_expired_hold_gives_its_money_back_the_next_time_the_session_is_touched(self, world):
        world.hold(DEPARTURE, CASA)
        world.clock.advance(timedelta(minutes=11))
        world.service.get_itinerary(world.session_id)
        assert world.rupees()[Account.HELD] == 0 and world.rupees()[Account.AVAILABLE] == 50_000


# ---- commit and the confirmation rule --------------------------------------------------


class TestConfirmation:
    def commit(self, world: World, held: dict, words: str, key: str | None = None, token: str | None = None) -> dict:
        return world.service.commit(world.session_id, held["hold_id"], token or held["token"], words, key or world.key())

    def assert_nothing_booked(self, world: World) -> None:
        assert world.supplier.live_bookings() == []
        assert world.rupees()[Account.COMMITTED] == 0
        assert world.service.get_itinerary(world.session_id)["bookings"] == []

    def test_no_traveller_words_means_no_booking_whatever_the_agent_claims(self, world):
        held = world.hold(DEPARTURE)
        refused = self.commit(world, held, "yes the traveller said book it")
        assert error_of(refused) == ErrorCode.CONFIRMATION_REQUIRED
        assert world.rupees()[Account.HELD] == 6_200
        self.assert_nothing_booked(world)

    def test_a_refusal_burns_nothing_and_the_same_key_can_retry(self, world):
        held = world.hold(DEPARTURE)
        assert error_of(self.commit(world, held, "yes book it", key="k1")) == ErrorCode.CONFIRMATION_REQUIRED
        world.traveller_says("yes, book it")
        assert self.commit(world, held, "yes book it", key="k1")["ok"]

    def test_the_traveller_saying_no_blocks_the_booking(self, world):
        held = world.hold(DEPARTURE)
        world.traveller_says("no, wait, not yet")
        assert error_of(self.commit(world, held, "no wait not yet")) == ErrorCode.CONFIRMATION_REQUIRED
        self.assert_nothing_booked(world)

    def test_a_later_stop_overrides_an_earlier_yes(self, world):
        held = world.hold(DEPARTURE)
        world.traveller_says("yes book it")
        world.traveller_says("actually stop")
        assert error_of(self.commit(world, held, "yes book it")) == ErrorCode.CONFIRMATION_REQUIRED

    def test_the_agent_must_quote_the_travellers_own_words(self, world):
        held = world.hold(DEPARTURE)
        world.traveller_says("yes book it")
        assert error_of(self.commit(world, held, "the user wants everything")) == ErrorCode.CONFIRMATION_REQUIRED
        self.assert_nothing_booked(world)

    def test_words_spoken_before_the_hold_do_not_count(self, world):
        world.traveller_says("yes book it")
        held = world.hold(DEPARTURE)
        assert error_of(self.commit(world, held, "yes book it")) == ErrorCode.CONFIRMATION_REQUIRED

    def test_a_wrong_token_is_refused_and_burns_nothing(self, world):
        held = world.hold(DEPARTURE)
        world.traveller_says("yes book it")
        assert error_of(self.commit(world, held, "yes book it", token="guess")) == ErrorCode.TOKEN_INVALID
        assert self.commit(world, held, "yes book it")["ok"]

    def test_a_used_token_cannot_book_again_under_a_new_key(self, world):
        held = world.hold(DEPARTURE)
        world.traveller_says("yes book it")
        assert self.commit(world, held, "yes book it")["ok"]
        assert error_of(self.commit(world, held, "yes book it")) == ErrorCode.TOKEN_INVALID
        assert world.supplier.booking_count(DEPARTURE) == 1

    def test_another_session_cannot_use_my_hold(self, world):
        held = world.hold(DEPARTURE)
        other = world.service.sessions.create_session().session_id
        world.service.update_profile(other, budget_inr=50_000)
        world.service.sessions.record_utterance(other, "yes book it", "voice_shell")
        stolen = world.service.commit(other, held["hold_id"], held["token"], "yes book it", "k")
        assert error_of(stolen) == ErrorCode.NOT_FOUND

    def test_an_expired_hold_is_refused_and_its_money_released(self, world):
        held = world.hold(DEPARTURE)
        world.traveller_says("yes book it")
        world.clock.advance(timedelta(minutes=11))
        assert error_of(self.commit(world, held, "yes book it")) == ErrorCode.HOLD_EXPIRED
        assert world.rupees()[Account.HELD] == 0 and world.rupees()[Account.AVAILABLE] == 50_000
        assert error_of(self.commit(world, held, "yes book it")) == ErrorCode.HOLD_EXPIRED
        self.assert_nothing_booked(world)

    def test_an_unknown_hold_is_not_found(self, world):
        world.traveller_says("yes")
        assert error_of(world.service.commit(world.session_id, "hold-nope", "t", "yes", "k")) == ErrorCode.NOT_FOUND

    def test_unverified_confirmation_is_off_by_default_and_labelled_when_on(self):
        world = make_world(ALLOW_UNVERIFIED_CONFIRMATION="true")
        held = world.hold(DEPARTURE)
        done = self.commit(world, held, "yes book it")
        assert done["ok"] and done["confirmation"] == Confirmation.UNVERIFIED
        assert "confirmation: unverified" in done["receipt"]["display"]

    def test_unverified_mode_never_overrides_what_the_traveller_really_said(self):
        world = make_world(ALLOW_UNVERIFIED_CONFIRMATION="true")
        held = world.hold(DEPARTURE)
        world.traveller_says("no wait")
        assert error_of(self.commit(world, held, "yes book it")) == ErrorCode.CONFIRMATION_REQUIRED

    def test_unverified_mode_still_needs_an_affirmative_quote(self):
        world = make_world(ALLOW_UNVERIFIED_CONFIRMATION="true")
        held = world.hold(DEPARTURE)
        assert error_of(self.commit(world, held, "maybe")) == ErrorCode.CONFIRMATION_REQUIRED

    def test_the_server_offers_to_ask_only_when_nobody_has_spoken(self, world):
        held = world.hold(DEPARTURE)
        ask = world.service.confirmation_question
        assert "6,200" in ask(world.session_id, "hold", held["hold_id"], held["token"], "yes")
        assert ask(world.session_id, "hold", held["hold_id"], "wrong", "yes") is None
        world.traveller_says("no")
        assert ask(world.session_id, "hold", held["hold_id"], held["token"], "yes") is None

    def test_the_server_never_offers_to_ask_in_unverified_mode(self):
        world = make_world(ALLOW_UNVERIFIED_CONFIRMATION="true")
        held = world.hold(DEPARTURE)
        assert world.service.confirmation_question(world.session_id, "hold", held["hold_id"], held["token"], "yes") is None


class TestCommit:
    def test_every_leg_is_booked_and_read_back(self, world):
        done = world.hold_and_commit(DEPARTURE, CASA, KAYAKING)
        assert [b["option_id"] for b in done["bookings"]] == [DEPARTURE, CASA, KAYAKING]
        assert done["total_paise"] == paise(20_700)
        assert all(world.supplier.booking_count(b["option_id"]) == 1 for b in done["bookings"])
        assert world.rupees() == {"available": 29_300, "held": 0, "committed": 20_700, "fees": 0, "refund_pending": 0, "refunded": 0}
        assert done["bookings"][0]["pnr"] and "reference is" in done["say"]
        assert_speakable(world, done)
        kinds = [event["kind"] for event in world.service.get_itinerary(world.session_id)["events"]]
        assert kinds == [EventKind.HELD, EventKind.COMMITTED, EventKind.COMMITTED, EventKind.COMMITTED]

    def test_the_same_key_returns_the_original_result_and_books_nothing_twice(self, world):
        held = world.hold(DEPARTURE, CASA)
        world.traveller_says("yes book it")
        first = world.service.commit(world.session_id, held["hold_id"], held["token"], "yes book it", "lost-response")
        again = world.service.commit(world.session_id, held["hold_id"], held["token"], "yes book it", "lost-response")
        assert again == first
        assert world.supplier.booking_count(DEPARTURE) == 1 and world.supplier.booking_count(CASA) == 1
        assert world.rupees()[Account.COMMITTED] == 18_200
        assert len(world.service.get_itinerary(world.session_id)["bookings"]) == 2

    def test_a_fare_change_voids_the_token_and_returns_a_fresh_quote(self, world):
        held = world.hold(DEPARTURE)
        world.traveller_says("yes book it")
        world.supplier.set_price(DEPARTURE, paise(6_900))
        changed = world.service.commit(world.session_id, held["hold_id"], held["token"], "yes book it", world.key())
        assert error_of(changed) == ErrorCode.PRICE_CHANGED
        assert changed["price_changes"] == [{"option_id": DEPARTURE, "old_paise": paise(6_200), "new_paise": paise(6_900)}]
        assert world.supplier.live_bookings() == []
        assert world.rupees()[Account.HELD] == 6_900  # only the fresh quote holds money
        assert_speakable(world, changed)
        assert error_of(world.service.commit(world.session_id, held["hold_id"], held["token"], "yes book it", world.key())) == ErrorCode.TOKEN_INVALID
        fresh = changed["new_hold"]
        world.traveller_says("yes go ahead")
        done = world.service.commit(world.session_id, fresh["hold_id"], fresh["token"], "yes go ahead", world.key())
        assert done["ok"] and world.rupees()[Account.COMMITTED] == 6_900

    def test_a_fare_change_that_no_longer_fits_the_budget_offers_no_new_hold(self):
        world = make_world(budget_rupees=7_000)
        held = world.hold(DEPARTURE)
        world.traveller_says("yes book it")
        world.supplier.set_price(DEPARTURE, paise(9_000))
        changed = world.service.commit(world.session_id, held["hold_id"], held["token"], "yes book it", world.key())
        assert error_of(changed) == ErrorCode.PRICE_CHANGED and changed["new_hold"] is None
        assert world.rupees()[Account.HELD] == 0 and world.rupees()[Account.AVAILABLE] == 7_000

    def test_a_later_leg_failing_cancels_the_earlier_legs_and_records_the_fee(self, world):
        held = world.hold(LEG_ONE, LEG_TWO)
        world.traveller_says("yes book it")
        world.supplier.fail_next_book(after=1)
        failed = world.service.commit(world.session_id, held["hold_id"], held["token"], "yes book it", world.key())
        assert error_of(failed) == ErrorCode.SUPPLIER_ERROR
        assert failed["cancelled_option_ids"] == [LEG_ONE] and failed["still_booked_option_ids"] == []
        assert world.supplier.live_bookings() == []
        # leg one cost 3,100 and its cancel fee is 1,000: the fee is lost, the rest is on its way back
        assert world.rupees() == {"available": 46_900, "held": 0, "committed": 0, "fees": 1_000, "refund_pending": 2_100, "refunded": 0}
        assert_books_balance(world)
        assert_speakable(world, failed)
        assert world.service.get_itinerary(world.session_id)["bookings"] == []

    def test_the_first_leg_failing_frees_everything(self, world):
        held = world.hold(LEG_ONE, LEG_TWO)
        world.traveller_says("yes book it")
        world.supplier.fail_next_book()
        failed = world.service.commit(world.session_id, held["hold_id"], held["token"], "yes book it", world.key())
        assert error_of(failed) == ErrorCode.SUPPLIER_ERROR
        assert world.rupees()[Account.AVAILABLE] == 50_000 and world.rupees()[Account.HELD] == 0

    def test_an_earlier_leg_that_cannot_be_undone_is_reported_not_hidden(self, world):
        held = world.hold(LEG_ONE, LEG_TWO)
        world.traveller_says("yes book it")
        world.supplier.fail_next_book(after=1)
        world.supplier.fail_next_cancel()
        failed = world.service.commit(world.session_id, held["hold_id"], held["token"], "yes book it", world.key())
        assert error_of(failed) == ErrorCode.SUPPLIER_ERROR
        assert failed["still_booked_option_ids"] == [LEG_ONE]
        assert [b["option_id"] for b in world.service.get_itinerary(world.session_id)["bookings"]] == [LEG_ONE]
        assert world.rupees()[Account.COMMITTED] == 3_100 and world.rupees()[Account.HELD] == 0
        assert_books_balance(world)

    def test_a_failure_while_recording_cancels_what_the_supplier_booked(self, world, monkeypatch):
        held = world.hold(DEPARTURE, CASA)
        world.traveller_says("yes book it")

        def boom(*_args, **_kwargs):
            raise RuntimeError("disk full")

        monkeypatch.setattr(BookingService, "_record_bookings", boom)
        with pytest.raises(RuntimeError, match="disk full"):
            world.service.commit(world.session_id, held["hold_id"], held["token"], "yes book it", "k")
        assert world.supplier.live_bookings() == []
        monkeypatch.undo()
        world.traveller_says("yes book it")  # the first yes was spent on the attempt that crashed
        retried = world.service.commit(world.session_id, held["hold_id"], held["token"], "yes book it", "k")
        assert retried["ok"] and world.supplier.booking_count(DEPARTURE) == 1


# ---- changes ---------------------------------------------------------------------------


@pytest.fixture
def booked(world) -> World:
    world.hold_and_commit(DEPARTURE, CASA, KAYAKING)
    return world


class TestProposeChange:
    def test_a_cancel_is_a_preview_that_changes_nothing(self, booked):
        before = booked.balances()
        proposal = booked.propose(Action.CANCEL, booked.booking_id(KAYAKING))
        assert proposal["ok"] and booked.balances() == before
        assert [(d["amount_paise"], d["fee_paise"], d["refund_paise"]) for d in proposal["diff"]] == [(paise(2_500), paise(300), paise(2_200))]
        assert proposal["token"] and proposal["confirm_phrase"]
        assert_speakable(booked, proposal)

    def test_a_replace_holds_the_new_price_and_shows_both_sides(self, booked):
        proposal = booked.propose(Action.REPLACE, booked.booking_id(CASA), new_option_id=SEA_BREEZE)
        assert booked.rupees()[Account.HELD] == 16_500 and booked.rupees()[Account.AVAILABLE] == 12_800
        assert [d["kind"] for d in proposal["diff"]] == ["cancel", "book"]
        assert proposal["diff"][0]["fee_paise"] == paise(500)  # the old stay's change fee, not its cancel fee

    def test_cancelling_nights_prices_the_nights_and_the_fee_separately(self, booked):
        proposal = booked.propose(Action.CANCEL_NIGHTS, booked.booking_id(CASA), nights=[day(0), day(1)])
        assert proposal["diff"][0]["amount_paise"] == paise(8_000)
        assert proposal["diff"][0]["fee_paise"] == paise(800)  # 2 nights x 400

    def test_a_replacement_that_does_not_fit_the_budget_is_refused_and_holds_nothing(self):
        world = make_world(budget_rupees=25_000)
        world.hold_and_commit(DEPARTURE, CASA, KAYAKING)  # 4,300 left
        refused = world.propose(Action.REPLACE, world.booking_id(CASA), new_option_id=TAJ)
        assert error_of(refused) == ErrorCode.INSUFFICIENT_FUNDS
        assert world.rupees()[Account.HELD] == 0
        assert_speakable(world, refused)

    def test_a_change_that_breaks_a_rule_with_no_resolution_is_refused(self, world):
        world.hold_and_commit(LEG_ONE, LEG_TWO)
        refused = world.propose(Action.REPLACE, world.booking_id(LEG_TWO), new_option_id=ILLEGAL_LEG_TWO)
        assert error_of(refused) == ErrorCode.RULE_VIOLATION
        assert world.rupees()[Account.HELD] == 0

    @pytest.mark.parametrize(
        "arguments",
        [
            {"action": "swap"},
            {"action": Action.REPLACE},  # no new option
            {"action": Action.CANCEL, "new_option_id": SEA_BREEZE},
            {"action": Action.REPLACE, "new_option_id": DEPARTURE},  # a flight for a hotel
            {"action": Action.CANCEL_NIGHTS},  # no nights
            {"action": Action.CANCEL_NIGHTS, "nights": [day(9)]},  # not a booked night
            {"action": Action.CANCEL_NIGHTS, "nights": [day(0), day(0)]},
        ],
    )  # fmt: skip
    def test_bad_requests_are_bad_input(self, booked, arguments):
        assert error_of(booked.propose(arguments.pop("action"), booked.booking_id(CASA), **arguments)) == ErrorCode.BAD_INPUT

    def test_nights_can_only_be_cancelled_on_a_stay(self, booked):
        refused = booked.propose(Action.CANCEL_NIGHTS, booked.booking_id(DEPARTURE), nights=[day(0)])
        assert error_of(refused) == ErrorCode.BAD_INPUT

    def test_an_unknown_booking_is_not_found(self, booked):
        assert error_of(booked.propose(Action.CANCEL, "bk-nope")) == ErrorCode.NOT_FOUND

    def test_another_sessions_booking_is_not_found(self, booked):
        other = booked.service.sessions.create_session().session_id
        proposal = booked.service.propose_change(other, Action.CANCEL, booked.booking_id(KAYAKING))
        assert error_of(proposal) == ErrorCode.NOT_FOUND

    def test_an_already_cancelled_booking_is_not_found(self, booked):
        kayaking = booked.booking_id(KAYAKING)
        assert booked.apply(booked.propose(Action.CANCEL, kayaking))["ok"]
        assert error_of(booked.propose(Action.CANCEL, kayaking)) == ErrorCode.NOT_FOUND


class TestApplyChange:
    def test_without_the_travellers_words_nothing_changes(self, booked):
        proposal = booked.propose(Action.CANCEL, booked.booking_id(KAYAKING))
        before = booked.balances()
        refused = booked.service.apply_change(booked.session_id, proposal["change_id"], proposal["token"], "yes drop it", booked.key())
        assert error_of(refused) == ErrorCode.CONFIRMATION_REQUIRED
        assert booked.balances() == before and booked.supplier.booking_count(KAYAKING) == 1

    def test_a_wrong_token_is_refused(self, booked):
        proposal = booked.propose(Action.CANCEL, booked.booking_id(KAYAKING))
        booked.traveller_says("yes drop it")
        refused = booked.service.apply_change(booked.session_id, proposal["change_id"], "guess", "yes drop it", booked.key())
        assert error_of(refused) == ErrorCode.TOKEN_INVALID

    def test_a_used_token_cannot_apply_twice_under_a_new_key(self, booked):
        proposal = booked.propose(Action.CANCEL, booked.booking_id(KAYAKING))
        assert booked.apply(proposal)["ok"]
        assert error_of(booked.apply(proposal)) == ErrorCode.TOKEN_INVALID
        assert booked.rupees()[Account.FEES] == 300

    def test_the_same_key_returns_the_original_result_and_charges_once(self, booked):
        proposal = booked.propose(Action.CANCEL, booked.booking_id(KAYAKING))
        booked.traveller_says("yes drop it")
        args = (booked.session_id, proposal["change_id"], proposal["token"], "yes drop it", "lost-response")
        first = booked.service.apply_change(*args)
        assert booked.service.apply_change(*args) == first
        assert booked.rupees()[Account.FEES] == 300 and booked.rupees()[Account.REFUND_PENDING] == 2_200

    def test_an_expired_proposal_releases_the_held_replacement_price(self, booked):
        proposal = booked.propose(Action.REPLACE, booked.booking_id(CASA), new_option_id=SEA_BREEZE)
        booked.traveller_says("yes do it")
        booked.clock.advance(timedelta(minutes=11))
        refused = booked.service.apply_change(booked.session_id, proposal["change_id"], proposal["token"], "yes do it", booked.key())
        assert error_of(refused) == ErrorCode.HOLD_EXPIRED
        assert booked.rupees()[Account.HELD] == 0 and booked.rupees()[Account.AVAILABLE] == 29_300

    def test_a_replacement_fare_change_voids_the_proposal_and_offers_a_new_one(self, booked):
        proposal = booked.propose(Action.REPLACE, booked.booking_id(CASA), new_option_id=SEA_BREEZE)
        booked.supplier.set_price(SEA_BREEZE, paise(18_000))
        booked.traveller_says("yes do it")
        changed = booked.service.apply_change(booked.session_id, proposal["change_id"], proposal["token"], "yes do it", booked.key())
        assert error_of(changed) == ErrorCode.PRICE_CHANGED
        assert booked.supplier.booking_count(SEA_BREEZE) == 0 and booked.supplier.booking_count(CASA) == 1
        assert booked.rupees()[Account.HELD] == 18_000
        assert changed["new_change"]["diff"][1]["amount_paise"] == paise(18_000)
        assert_speakable(booked, changed)

    def test_a_replacement_where_the_old_cancel_fails_leaves_only_the_old_booking(self, booked):
        proposal = booked.propose(Action.REPLACE, booked.booking_id(CASA), new_option_id=SEA_BREEZE)
        booked.traveller_says("yes do it")
        booked.supplier.fail_next_cancel()
        failed = booked.service.apply_change(booked.session_id, proposal["change_id"], proposal["token"], "yes do it", booked.key())
        assert error_of(failed) == ErrorCode.SUPPLIER_ERROR
        assert booked.supplier.booking_count(CASA) == 1 and booked.supplier.booking_count(SEA_BREEZE) == 0
        assert booked.rupees()[Account.HELD] == 0
        assert_books_balance(booked)

    def test_a_proposal_goes_stale_when_its_booking_was_changed_meanwhile(self, booked):
        kayaking = booked.booking_id(KAYAKING)
        proposal = booked.propose(Action.CANCEL, kayaking)
        assert booked.service.record_supplier_cancellation(booked.session_id, kayaking, paise(2_500))["ok"]
        assert error_of(booked.apply(proposal)) == ErrorCode.TOKEN_INVALID
        assert booked.rupees()[Account.FEES] == 0

    def test_a_new_proposal_for_the_same_booking_replaces_the_old_one_and_frees_its_money(self, booked):
        casa = booked.booking_id(CASA)
        first = booked.propose(Action.REPLACE, casa, new_option_id=SEA_BREEZE)
        assert booked.rupees()[Account.HELD] == 16_500
        second = booked.propose(Action.REPLACE, casa, new_option_id=SEA_BREEZE)  # same hotel again after a "no"
        assert second["ok"], second
        assert booked.rupees()[Account.HELD] == 16_500  # held once, not twice
        assert error_of(booked.apply(first)) == ErrorCode.TOKEN_INVALID
        assert booked.apply(second)["ok"]
        assert_books_balance(booked)

    def test_a_replacement_hold_is_given_back_when_its_booking_goes_stale(self, booked):
        casa = booked.booking_id(CASA)
        replace = booked.propose(Action.REPLACE, casa, new_option_id=SEA_BREEZE)
        assert booked.apply(booked.propose(Action.CANCEL, casa))["ok"]
        assert error_of(booked.apply(replace)) == ErrorCode.TOKEN_INVALID
        assert booked.rupees()[Account.HELD] == 0

    def test_cancelling_every_night_closes_the_booking(self, booked):
        casa = booked.booking_id(CASA)
        done = booked.apply(booked.propose(Action.CANCEL_NIGHTS, casa, nights=[day(0), day(1), day(2)]))
        assert done["ok"] and done["fee_paise"] == paise(1_200)
        itinerary = booked.service.get_itinerary(booked.session_id)
        assert casa not in [b["booking_id"] for b in itinerary["bookings"]]
        assert booked.rupees()[Account.COMMITTED] == 8_700 and booked.rupees()[Account.FEES] == 1_200
        assert_books_balance(booked)

    def test_cancelling_one_night_keeps_the_rest_booked(self, booked):
        casa = booked.booking_id(CASA)
        assert booked.apply(booked.propose(Action.CANCEL_NIGHTS, casa, nights=[day(2)]))["ok"]
        stay_row = next(b for b in booked.service.get_itinerary(booked.session_id)["bookings"] if b["booking_id"] == casa)
        assert stay_row["nights"] == [day(0), day(1)] and stay_row["amount_paise"] == paise(8_000)

    def test_a_follow_up_with_a_different_fee_than_the_rule_assumed_states_the_real_fee(self, world):
        world.hold_and_commit(DEPARTURE, flight_back(), CASA)
        casa = world.booking_id(CASA)
        flight = world.booking_id(DEPARTURE)
        done = world.apply(world.propose(Action.CANCEL, flight))  # leaves only the return flight
        (follow_up,) = done["follow_ups"]
        assert follow_up["diff"][0]["nights"] == [day(0), day(1), day(2)]
        assert follow_up["diff"][0]["fee_paise"] == paise(1_200)  # three nights at 400 each
        assert "one thousand two hundred rupees" in follow_up["say"]
        assert follow_up["diff"][0]["booking_id"] == casa
        assert_speakable(world, done)


# ---- supplier-side events --------------------------------------------------------------


class TestSupplierEvents:
    def test_an_airline_cancellation_refunds_in_full_and_proposes_the_knock_ons(self, world):
        world.hold_and_commit(DEPARTURE, flight_back(), CASA)
        outbound = world.booking_id(DEPARTURE)
        booking = next(b for b in world.service._load_bookings(world.session_id) if b.id == outbound)
        refund = world.supplier.airline_cancel(booking.supplier_booking())
        outcome = world.service.record_supplier_cancellation(world.session_id, outbound, refund)
        assert outcome["ok"] and outcome["refund_paise"] == paise(6_200)
        assert world.rupees()[Account.REFUND_PENDING] == 6_200 and world.rupees()[Account.FEES] == 0
        assert [f["diff"][0]["nights"] for f in outcome["follow_ups"]] == [[day(0), day(1), day(2)]]
        events = [e["kind"] for e in world.service.get_itinerary(world.session_id)["events"]]
        assert EventKind.SUPPLIER_CANCELLED in events
        assert_books_balance(world)

    def test_the_refund_must_match_what_is_committed(self, world):
        world.hold_and_commit(DEPARTURE)
        outcome = world.service.record_supplier_cancellation(world.session_id, world.booking_id(DEPARTURE), 1)
        assert error_of(outcome) == ErrorCode.BAD_INPUT

    def test_cancelling_an_unknown_booking_is_a_refusal_not_an_exception(self, world):
        outcome = world.service.record_supplier_cancellation(world.session_id, "bk-nope", 100)
        assert error_of(outcome) == ErrorCode.NOT_FOUND

    def test_the_supplier_cancellation_sentence_starts_with_a_capital(self, world):
        world.hold_and_commit(DEPARTURE)
        booking = world.booking_id(DEPARTURE)
        outcome = world.service.record_supplier_cancellation(world.session_id, booking, paise(6_200))
        assert ". Six thousand two hundred rupees is on its way back" in outcome["say"]

    def test_a_refund_is_spendable_only_once_the_supplier_confirms_it(self):
        world = make_world(budget_rupees=10_000)
        world.hold_and_commit(DEPARTURE)  # 3,800 left
        assert world.apply(world.propose(Action.CANCEL, world.booking_id(DEPARTURE)))["ok"]
        assert world.rupees()[Account.REFUND_PENDING] == 4_700 and world.service.ledger.spendable(world.session_id) == paise(3_800)
        assert error_of(world.hold(SEA_BREEZE)) == ErrorCode.INSUFFICIENT_FUNDS
        closed = world.closed_booking_id(DEPARTURE)
        assert world.service.confirm_refund(world.session_id, closed, paise(4_700)) == paise(4_700)
        assert world.rupees()[Account.REFUNDED] == 4_700
        assert world.hold(f"stay:casa-calangute:{day(0)}:{day(2)}")["ok"]  # 8,000 now fits
        assert_books_balance(world)

    def test_confirming_when_nothing_is_pending_does_nothing(self, world):
        assert world.service.confirm_refund(world.session_id, "bk-none", 0) == 0

    def test_a_supplier_that_pays_a_different_amount_is_a_discrepancy_not_a_confirmation(self, world):
        world.hold_and_commit(DEPARTURE)
        assert world.apply(world.propose(Action.CANCEL, world.booking_id(DEPARTURE)))["ok"]
        closed = world.closed_booking_id(DEPARTURE)
        with pytest.raises(ValueError, match="pending"):
            world.service.confirm_refund(world.session_id, closed, paise(4_600))
        assert world.rupees()[Account.REFUND_PENDING] == 4_700 and world.rupees()[Account.REFUNDED] == 0


# ---- itinerary, reconcile, isolation ---------------------------------------------------


class TestItineraryAndReconcile:
    def test_the_itinerary_lists_bookings_holds_changes_and_violations(self, world):
        world.hold_and_commit(DEPARTURE, CASA)
        held = world.hold(KAYAKING)
        proposal = world.propose(Action.CANCEL, world.booking_id(CASA))
        itinerary = world.service.get_itinerary(world.session_id)
        assert [b["option_id"] for b in itinerary["bookings"]] == [DEPARTURE, CASA]
        assert [h["hold_id"] for h in itinerary["holds"]] == [held["hold_id"]]
        assert [c["id"] for c in itinerary["pending_changes"]] == [proposal["change_id"]]
        assert "token" not in str(itinerary["holds"]) and held["token"] not in str(itinerary)
        assert itinerary["violations"] == []
        assert_speakable(world, itinerary)

    def test_a_rule_problem_with_a_fix_is_flagged_on_the_hold_and_its_fee_is_speakable_later(self, world):
        held = world.hold(flight_out(1), CASA)  # Friday night's hotel before a Saturday flight
        assert held["ok"] and [k["rule"] for k in held["knock_ons"]] == ["stay_nights_match_flights"]
        assert "Heads up" in held["say"]
        world.traveller_says("yes book it")
        assert world.service.commit(world.session_id, held["hold_id"], held["token"], "yes book it", "k")["ok"]
        itinerary = world.service.get_itinerary(world.session_id)
        assert [v["rule"] for v in itinerary["violations"]] == ["stay_nights_match_flights"]
        assert "four hundred rupee fee" in itinerary["say"]
        assert_speakable(world, itinerary)

    def test_reconcile_lists_each_bookings_money(self, booked):
        kayaking = booked.booking_id(KAYAKING)
        assert booked.apply(booked.propose(Action.CANCEL, kayaking))["ok"]
        closing = booked.service.reconcile(booked.session_id)
        per_booking = {b["booking_id"]: b for b in closing["bookings"]}
        assert per_booking[kayaking]["fees_paise"] == paise(300) and per_booking[kayaking]["refund_pending_paise"] == paise(2_200)
        assert closing["reconciled"] and sum(closing["balances"].values()) == closing["budget_paise"]
        assert_speakable(booked, closing)

    def test_reconcile_with_no_budget_says_so(self):
        world = make_world(budget_rupees=None)
        closing = world.service.reconcile(world.session_id)
        assert closing["ok"] and "No budget" in closing["say"]

    def test_the_itinerary_snapshot_lists_only_live_bookings(self, booked):
        assert {item["title"] for item in booked.service.itinerary_snapshot(booked.session_id)} == {
            "IndiGo 6E 512 BLR to GOI", "Casa Calangute", "Kayaking",
        }  # fmt: skip
        assert booked.apply(booked.propose(Action.CANCEL, booked.booking_id(KAYAKING)))["ok"]
        assert len(booked.service.itinerary_snapshot(booked.session_id)) == 2

    def test_sessions_are_sandboxes_with_their_own_money(self, booked):
        other = booked.service.sessions.create_session().session_id
        assert booked.service.get_itinerary(other)["bookings"] == []
        assert booked.service.ledger.budget(other) == 0

    def test_unknown_sessions_get_a_bad_input_error_not_a_crash(self, world):
        assert error_of(world.service.get_profile("nobody")) == ErrorCode.BAD_INPUT


class TestEveryAmountIsSpeakable:
    """The checker blocks any spoken amount no receipt backs, so every sentence must pass it."""

    def test_the_whole_journey(self, world):
        service, session_id = world.service, world.session_id
        spoken = [
            service.search_flights(session_id, "BLR", "GOI", "friday")["say"],
            service.recommend(session_id, [DEPARTURE, f"flight:AI567:{day(0)}"], wants="morning")["say"],
        ]
        held = world.hold(DEPARTURE, CASA, KAYAKING)
        spoken.append(held["say"])
        world.traveller_says("yes book it")
        spoken.append(service.commit(session_id, held["hold_id"], held["token"], "yes book it", "k")["say"])
        spoken.append(service.get_itinerary(session_id)["say"])
        proposal = world.propose(Action.REPLACE, world.booking_id(CASA), new_option_id=SEA_BREEZE)
        spoken.append(proposal["say"])
        spoken.append(world.apply(proposal)["say"])
        spoken.append(service.reconcile(session_id)["say"])
        allowed = service.receipts.amounts(session_id)
        assert all(check(sentence, allowed).ok for sentence in spoken)

    def test_receipts_verify_against_the_public_key(self, booked):
        from nomad_mcp.receipts import verify_signature

        receipts = booked.service.receipts.for_session(booked.session_id)
        key = booked.service.receipt_public_key()
        assert receipts and all(verify_signature(r.signed_body(), r.signature, key) for r in receipts)


def test_status_constants_cover_what_the_service_writes(booked):
    statuses = {row[0] for row in booked.service._conn.execute("SELECT DISTINCT status FROM bookings")}
    assert statuses == {Status.BOOKED}
