"""Simulated supplier: finale numbers, fee rules, extra trips and failure injection."""

from dataclasses import replace
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from nomad_mcp.config import load_settings
from nomad_mcp.constants import FlightsSource, OptionKind
from nomad_mcp.money import rupees
from nomad_mcp.speech import say_time
from nomad_mcp.suppliers import CompositeSupplier, SerpApiSupplier, SimulatedSupplier, SupplierBooking, get_supplier
from nomad_mcp.suppliers.base import (
    Attr,
    Option,
    OptionNotFound,
    PolicyKey,
    SupplierError,
    TimeOfDay,
    UnknownPlace,
    next_friday,
)

F = date(2026, 12, 4)  # a Friday


def day(offset: int) -> date:
    return F + timedelta(days=offset)


@pytest.fixture
def supplier() -> SimulatedSupplier:
    return SimulatedSupplier(anchor=F)


def flights(supplier, origin, destination, offset, **query):
    return supplier.search(OptionKind.FLIGHT, origin=origin, destination=destination, date=day(offset), **query)


def by_title(options, fragment):
    matches = [option for option in options if fragment in option.title]
    assert len(matches) == 1, [option.title for option in options]
    return matches[0]


def book(supplier, option):
    result = supplier.book(option, "session-1")
    return SupplierBooking(option, result["supplier_ref"], result["pnr"])


def test_next_friday_is_strictly_after_today():
    assert next_friday(date(2026, 12, 3)) == F  # Thursday
    assert next_friday(F) == day(7)  # on a Friday, the following one
    assert next_friday(date(2026, 12, 5)) == day(7)  # Saturday


def test_default_anchor_is_a_future_friday():
    anchor = SimulatedSupplier().anchor
    assert anchor.weekday() == 4 and anchor > date.today()


def test_finale_flight_prices_and_times(supplier):
    friday = by_title(flights(supplier, "BLR", "Goa", 0), "6E 512")
    saturday = by_title(flights(supplier, "BLR", "Goa", 1), "6E 512")
    assert (friday.price_paise, saturday.price_paise) == (rupees(6200), rupees(7000))
    assert say_time(friday.start) == "7:10 in the morning"
    assert friday.policy[PolicyKey.CHANGE_FEE] == rupees(700)
    assert friday.id != saturday.id


def test_flight_alternatives(supplier):
    friday = flights(supplier, "BLR", "GOI", 0)
    assert by_title(friday, "Air India").price_paise == rupees(6900)
    assert say_time(by_title(friday, "Air India").start) == "9:40 in the morning"
    red_eye = by_title(friday, "Akasa")
    assert red_eye.price_paise == rupees(4900) and red_eye.attrs[Attr.RED_EYE]
    assert red_eye.end.date() == day(1)  # lands after midnight
    akasa_saturday = by_title(flights(supplier, "BLR", "GOI", 1), "Akasa")
    assert (akasa_saturday.price_paise, say_time(akasa_saturday.start)) == (rupees(7400), "10:15 in the morning")


def test_time_of_day_filter(supplier):
    morning = flights(supplier, "BLR", "GOI", 0, time_of_day=TimeOfDay.MORNING)
    assert {option.attrs[Attr.AIRLINE] for option in morning} == {"IndiGo", "Air India"}
    night = flights(supplier, "BLR", "GOI", 0, time_of_day=TimeOfDay.NIGHT)
    assert [option.attrs[Attr.AIRLINE] for option in night] == ["Akasa Air"]


def test_time_of_day_must_be_a_known_word(supplier):
    with pytest.raises(ValueError, match="time_of_day"):
        flights(supplier, "BLR", "GOI", 0, time_of_day="teatime")


def test_return_flights_exist_on_monday(supplier):
    back = flights(supplier, "GOI", "BLR", 3)
    assert len(back) >= 3 and all(option.attrs[Attr.DESTINATION] == "BLR" for option in back)


def test_search_with_no_flights_that_day_is_empty(supplier):
    assert flights(supplier, "BLR", "GOI", 2) == []


def test_finale_stays(supplier):
    stays = supplier.search(OptionKind.STAY, city="Goa", check_in=F, check_out=day(3))
    assert by_title(stays, "Casa Calangute").price_paise == rupees(12000)
    sea_breeze = by_title(stays, "Sea Breeze")
    assert sea_breeze.price_paise == rupees(16500)
    assert sea_breeze.attrs[Attr.NIGHTS] == [F.isoformat(), day(1).isoformat(), day(2).isoformat()]
    assert sea_breeze.attrs[Attr.PER_NIGHT] == rupees(5500)
    assert by_title(stays, "Taj Fort Aguada").price_paise == rupees(42000)
    assert by_title(stays, "Casa Calangute").policy[PolicyKey.CHANGE_FEE] == rupees(500)
    assert sea_breeze.policy[PolicyKey.PER_NIGHT_CANCEL_FEE] == rupees(800)


def test_beach_facing_filter(supplier):
    beach = supplier.search(OptionKind.STAY, city="goa", check_in=F, check_out=day(3), beach_facing=True)
    assert {option.title for option in beach} == {"Sea Breeze Candolim", "Taj Fort Aguada"}
    inland = supplier.search(OptionKind.STAY, city="goa", check_in=F, check_out=day(3), beach_facing=False)
    assert all(not option.attrs[Attr.BEACH_FACING] for option in inland)


@pytest.mark.parametrize("nights", [0, -1, 31])
def test_stay_length_is_bounded(supplier, nights):
    with pytest.raises(ValueError, match="nights"):
        supplier.search(OptionKind.STAY, city="goa", check_in=F, check_out=day(nights))


def test_stay_times_are_local(supplier):
    option = by_title(supplier.search(OptionKind.STAY, city="goa", check_in=F, check_out=day(1)), "Casa")
    assert option.start.tzinfo == ZoneInfo("Asia/Kolkata")
    assert (option.start.hour, option.end.hour) == (14, 11)


def test_finale_activities(supplier):
    activities = supplier.search(OptionKind.ACTIVITY, city="goa", date_from=day(2), date_to=day(2))
    kayak = by_title(activities, "Kayaking")
    assert (kayak.price_paise, say_time(kayak.start)) == (rupees(2500), "8 in the morning")
    assert kayak.start.date() == day(2)
    assert kayak.policy[PolicyKey.CANCEL_FEE] == rupees(300)
    assert by_title(activities, "Scuba").price_paise == rupees(4500)
    assert by_title(activities, "Dolphin").price_paise == rupees(1200)
    assert by_title(activities, "Spice").price_paise == rupees(1800)


def test_activity_query_and_range(supplier):
    water = supplier.search(OptionKind.ACTIVITY, city="goa", date_from=F, date_to=day(1), query="water")
    assert {option.title for option in water} == {"Kayaking", "Scuba diving", "Dolphin cruise"}
    assert len(water) == 6  # three activities on two days


def test_activity_range_must_not_be_backwards_or_huge(supplier):
    with pytest.raises(ValueError):
        supplier.search(OptionKind.ACTIVITY, city="goa", date_from=day(2), date_to=F)
    with pytest.raises(ValueError):
        supplier.search(OptionKind.ACTIVITY, city="goa", date_from=F, date_to=day(40))


def test_jaipur_weekend_from_delhi(supplier):
    out = flights(supplier, "DEL", "JAI", 0)
    back = flights(supplier, "JAI", "DEL", 2)
    assert out and back
    assert supplier.search(OptionKind.STAY, city="Jaipur", check_in=F, check_out=day(2))


def test_delhi_connection_legs(supplier):
    first = by_title(flights(supplier, "BLR", "HYD", 0), "6E 7101")
    comfortable = by_title(flights(supplier, "HYD", "DEL", 0), "6E 7202")
    tight = by_title(flights(supplier, "HYD", "DEL", 0), "AI 9333")
    assert comfortable.start - first.end == timedelta(minutes=60)
    assert tight.start - first.end < timedelta(minutes=60)  # exercises the connection rule
    assert flights(supplier, "DEL", "BLR", 0)


def test_kochi_family_trip(supplier):
    assert flights(supplier, "Bengaluru", "Cochin", 0) and flights(supplier, "COK", "BLR", 3)
    assert supplier.search(OptionKind.STAY, city="Kochi", check_in=F, check_out=day(3))
    assert supplier.search(OptionKind.ACTIVITY, city="Kochi", date_from=F, date_to=day(3))


def test_dubai_is_international_with_local_times(supplier):
    out = by_title(flights(supplier, "BLR", "DXB", 0), "EK 567")
    assert out.attrs[Attr.INTERNATIONAL] is True
    assert out.start.tzinfo == ZoneInfo("Asia/Kolkata") and out.end.tzinfo == ZoneInfo("Asia/Dubai")
    assert out.end == out.start + timedelta(minutes=245)  # same instant arithmetic across zones
    assert by_title(flights(supplier, "BLR", "GOI", 0), "Air India").attrs[Attr.INTERNATIONAL] is False
    assert flights(supplier, "DXB", "BLR", 4)


def test_every_option_round_trips_through_get_and_dict(supplier):
    routes = [("BLR", "GOI", 0), ("GOI", "BLR", 3), ("DEL", "JAI", 0), ("BLR", "HYD", 0), ("BLR", "DXB", 0)]
    options = [o for origin, destination, offset in routes for o in flights(supplier, origin, destination, offset)]
    options += supplier.search(OptionKind.STAY, city="dubai", check_in=F, check_out=day(2))
    options += supplier.search(OptionKind.ACTIVITY, city="dubai", date_from=F, date_to=day(1))
    for option in options:
        assert supplier.get(option.id) == option
        assert Option.from_dict(option.to_dict()) == option
        assert Option.from_dict(option.to_dict()).start.tzinfo == option.start.tzinfo


def test_unknown_place_is_rejected(supplier):
    with pytest.raises(UnknownPlace):
        flights(supplier, "BLR", "Atlantis", 0)
    with pytest.raises(UnknownPlace):
        supplier.search(OptionKind.STAY, city="  ", check_in=F, check_out=day(1))


@pytest.mark.parametrize(
    "option_id",
    ["", "flight:6E512", "flight:NOPE:2026-12-04", "flight:6E512:2026-12-06", "stay:nope:2026-12-04:2026-12-05",
     "activity:kayaking:garbage", "hotel:x"],
)
def test_unknown_option_ids(supplier, option_id):
    with pytest.raises((OptionNotFound, ValueError)):
        supplier.get(option_id)


def test_search_rejects_unknown_kind(supplier):
    with pytest.raises(ValueError, match="kind"):
        supplier.search("cruise")


def test_book_returns_pnr_for_flights_only(supplier):
    flight = by_title(flights(supplier, "BLR", "GOI", 0), "6E 512")
    stay = by_title(supplier.search(OptionKind.STAY, city="goa", check_in=F, check_out=day(3)), "Casa")
    result = supplier.book(flight, "s")
    assert len(result["pnr"]) == 6 and result["supplier_ref"].startswith("SIM-")
    assert supplier.book(stay, "s")["pnr"] is None


def test_book_validates_inputs(supplier):
    flight = flights(supplier, "BLR", "GOI", 0)[0]
    with pytest.raises(TypeError):
        supplier.book("not an option", "s")
    with pytest.raises(ValueError):
        supplier.book(flight, "")


def test_flight_cancel_charges_policy_fee(supplier):
    flight = by_title(flights(supplier, "BLR", "GOI", 0), "6E 512")
    outcome = supplier.cancel(book(supplier, flight))
    assert outcome == {"fee_paise": rupees(1500), "refund_paise": rupees(6200 - 1500)}


def test_stay_full_cancel_matches_finale_casa_fee(supplier):
    casa = by_title(supplier.search(OptionKind.STAY, city="goa", check_in=F, check_out=day(3)), "Casa")
    assert supplier.cancel(book(supplier, casa)) == {"fee_paise": rupees(500), "refund_paise": rupees(11500)}


def test_cancel_one_night_matches_finale_step_four(supplier):
    sea_breeze = by_title(supplier.search(OptionKind.STAY, city="goa", check_in=F, check_out=day(3)), "Sea Breeze")
    booking = book(supplier, sea_breeze)
    outcome = supplier.cancel(booking, nights=[F.isoformat()])
    assert outcome == {"fee_paise": rupees(800), "refund_paise": rupees(4700)}


def test_activity_cancel_matches_finale_step_five(supplier):
    kayak = by_title(supplier.search(OptionKind.ACTIVITY, city="goa", date_from=day(2), date_to=day(2)), "Kayak")
    assert supplier.cancel(book(supplier, kayak)) == {"fee_paise": rupees(300), "refund_paise": rupees(2200)}


def test_night_cancellations_are_per_night_and_never_repeat(supplier):
    sea_breeze = by_title(supplier.search(OptionKind.STAY, city="goa", check_in=F, check_out=day(3)), "Sea Breeze")
    booking = book(supplier, sea_breeze)
    both = [F.isoformat(), day(1).isoformat()]
    assert supplier.cancel(booking, nights=both) == {"fee_paise": rupees(1600), "refund_paise": rupees(9400)}
    with pytest.raises(ValueError, match="not booked"):
        supplier.cancel(booking, nights=[F.isoformat()])
    # the one remaining night is charged the whole-booking fee, capped at what is left
    assert supplier.cancel(booking) == {"fee_paise": rupees(1000), "refund_paise": rupees(4500)}


def test_cancelling_every_night_closes_the_booking(supplier):
    casa = by_title(supplier.search(OptionKind.STAY, city="goa", check_in=F, check_out=day(1)), "Casa")
    booking = book(supplier, casa)
    supplier.cancel(booking, nights=[F.isoformat()])
    assert supplier.booking_count(casa.id) == 0
    with pytest.raises(SupplierError, match="already"):
        supplier.cancel(booking)


@pytest.mark.parametrize("nights", [[], ["2026-12-04", "2026-12-04"]])
def test_bad_night_lists_are_rejected(supplier, nights):
    casa = by_title(supplier.search(OptionKind.STAY, city="goa", check_in=F, check_out=day(3)), "Casa")
    with pytest.raises(ValueError):
        supplier.cancel(book(supplier, casa), nights=nights)


def test_nights_only_apply_to_stays(supplier):
    flight = by_title(flights(supplier, "BLR", "GOI", 0), "6E 512")
    with pytest.raises(ValueError, match="stays"):
        supplier.cancel(book(supplier, flight), nights=[F.isoformat()])


def test_cancel_unknown_booking(supplier):
    flight = flights(supplier, "BLR", "GOI", 0)[0]
    with pytest.raises(OptionNotFound):
        supplier.cancel(SupplierBooking(flight, "SIM-NOPE"))


def test_cancel_twice_is_refused(supplier):
    flight = flights(supplier, "BLR", "GOI", 0)[0]
    booking = book(supplier, flight)
    supplier.cancel(booking)
    with pytest.raises(SupplierError, match="already"):
        supplier.cancel(booking)


def test_fail_next_book_fails_exactly_the_chosen_call(supplier):
    first, second, third = flights(supplier, "BLR", "GOI", 0)
    supplier.fail_next_book(after=1)
    supplier.book(first, "s")
    with pytest.raises(SupplierError, match="book"):
        supplier.book(second, "s")
    supplier.book(third, "s")  # one-shot: the hook disarms itself
    assert supplier.booking_count(second.id) == 0


def test_fail_next_cancel_leaves_booking_standing(supplier):
    flight = flights(supplier, "BLR", "GOI", 0)[0]
    booking = book(supplier, flight)
    supplier.fail_next_cancel()
    with pytest.raises(SupplierError, match="cancel"):
        supplier.cancel(booking)
    assert supplier.booking_count(flight.id) == 1
    supplier.cancel(booking)
    assert supplier.booking_count(flight.id) == 0


@pytest.mark.parametrize("after", [-1, True, "1"])
def test_failure_hooks_validate_after(supplier, after):
    with pytest.raises(ValueError):
        supplier.fail_next_book(after=after)


def test_set_price_changes_what_reprice_and_search_see(supplier):
    flight = by_title(flights(supplier, "BLR", "GOI", 0), "6E 512")
    supplier.set_price(flight.id, rupees(6500))
    assert supplier.reprice(flight.id) == rupees(6500)
    assert by_title(flights(supplier, "BLR", "GOI", 0), "6E 512").price_paise == rupees(6500)
    supplier.clear_prices()
    assert supplier.reprice(flight.id) == rupees(6200)


def test_book_refuses_a_stale_price(supplier):
    flight = by_title(flights(supplier, "BLR", "GOI", 0), "6E 512")
    supplier.set_price(flight.id, rupees(6500))
    with pytest.raises(SupplierError, match="now costs"):
        supplier.book(flight, "s")
    assert supplier.booking_count(flight.id) == 0


def test_set_price_on_a_stay_keeps_per_night_consistent(supplier):
    sea_breeze = by_title(supplier.search(OptionKind.STAY, city="goa", check_in=F, check_out=day(3)), "Sea Breeze")
    supplier.set_price(sea_breeze.id, rupees(18000))
    assert supplier.get(sea_breeze.id).attrs[Attr.PER_NIGHT] == rupees(6000)
    with pytest.raises(ValueError, match="per night"):
        supplier.set_price(sea_breeze.id, rupees(18000) + 1)


@pytest.mark.parametrize("price", [0, -5, 6200.5, True])
def test_set_price_validates(supplier, price):
    flight = flights(supplier, "BLR", "GOI", 0)[0]
    with pytest.raises((TypeError, ValueError)):
        supplier.set_price(flight.id, price)


def test_airline_cancel_refunds_in_full_without_fee(supplier):
    flight = by_title(flights(supplier, "BLR", "GOI", 0), "6E 512")
    booking = book(supplier, flight)
    assert supplier.airline_cancel(booking) == rupees(6200)
    assert supplier.booking_count(flight.id) == 0
    with pytest.raises(SupplierError, match="supplier_cancelled"):
        supplier.airline_cancel(booking)


def test_airline_cancel_of_partly_cancelled_stay_refunds_what_is_left(supplier):
    sea_breeze = by_title(supplier.search(OptionKind.STAY, city="goa", check_in=F, check_out=day(3)), "Sea Breeze")
    booking = book(supplier, sea_breeze)
    supplier.cancel(booking, nights=[F.isoformat()])
    assert supplier.airline_cancel(booking) == rupees(11000)


def test_live_bookings_expose_duplicates(supplier):
    flight = flights(supplier, "BLR", "GOI", 0)[0]
    book(supplier, flight)
    book(supplier, flight)
    assert supplier.booking_count(flight.id) == 2


def test_option_validation():
    naive = datetime(2026, 12, 4, 7, 10)
    aware = naive.replace(tzinfo=ZoneInfo("Asia/Kolkata"))
    base = dict(id="x", kind=OptionKind.FLIGHT, supplier="s", title="t", city="c", price_paise=100)
    with pytest.raises(ValueError, match="timezone-aware"):
        Option(start=naive, end=aware, **base)
    with pytest.raises(ValueError, match="before it starts"):
        Option(start=aware, end=aware - timedelta(hours=1), **base)
    with pytest.raises(ValueError, match="kind"):
        Option(start=aware, end=aware, **{**base, "kind": "cruise"})
    with pytest.raises(TypeError):
        Option(start=aware, end=aware, **{**base, "price_paise": 99.5})
    with pytest.raises(ValueError, match="policy"):
        Option(start=aware, end=aware, policy={PolicyKey.CANCEL_FEE: -1}, **base)


def test_missing_fee_is_an_error_not_a_free_cancellation():
    moment = datetime(2026, 12, 4, 7, 10, tzinfo=ZoneInfo("Asia/Kolkata"))
    option = Option(id="x", kind=OptionKind.ACTIVITY, supplier="s", title="t", city="c", start=moment, end=moment,
                    price_paise=100)
    with pytest.raises(ValueError, match="no cancel_fee_paise"):
        option.fee(PolicyKey.CANCEL_FEE)


def _env(**extra):
    return {"AGENT": "rules", **extra}


def test_factory_defaults_to_simulated():
    assert isinstance(get_supplier(load_settings(_env())), SimulatedSupplier)


def test_factory_builds_duffel_flights_with_simulated_stays():
    settings = load_settings(_env(FLIGHTS_SOURCE=FlightsSource.DUFFEL, DUFFEL_TOKEN="duffel_test_abc"))
    supplier = get_supplier(settings, anchor=F)
    assert isinstance(supplier, CompositeSupplier) and supplier.anchor == F
    assert supplier.search(OptionKind.STAY, city="goa", check_in=F, check_out=day(1))


def test_factory_refuses_duffel_without_token():
    settings = load_settings(_env(FLIGHTS_SOURCE=FlightsSource.DUFFEL, DUFFEL_TOKEN="duffel_test_abc"))
    settings = replace(settings, duffel_token=None)  # config already refuses this; the factory must too
    with pytest.raises(ValueError, match="DUFFEL_TOKEN"):
        get_supplier(settings)



def test_factory_builds_serpapi_flights_with_simulated_stays():
    settings = load_settings(_env(FLIGHTS_SOURCE=FlightsSource.SERPAPI, SERPAPI_KEY="serp_unit"))
    supplier = get_supplier(settings, anchor=F)
    assert isinstance(supplier, CompositeSupplier) and isinstance(supplier._flights, SerpApiSupplier)
    assert supplier.search(OptionKind.STAY, city="goa", check_in=F, check_out=day(1))


def test_factory_refuses_serpapi_without_key():
    settings = replace(load_settings(_env(FLIGHTS_SOURCE=FlightsSource.SERPAPI, SERPAPI_KEY="serp_unit")), serpapi_key=None)
    with pytest.raises(ValueError, match="SERPAPI_KEY"):
        get_supplier(settings)

# ---- the anchor Friday follows the calendar ------------------------------------------------------


def test_a_server_left_running_past_its_friday_still_finds_the_finale_flights():
    today = [date(2026, 12, 2)]  # a Wednesday: F is 4 December
    supplier = SimulatedSupplier(today=lambda: today[0])
    assert supplier.search(OptionKind.FLIGHT, origin="BLR", destination="GOI", date=date(2026, 12, 4))

    today[0] = date(2026, 12, 5)  # Saturday: F is now 11 December
    assert supplier.anchor == date(2026, 12, 11)
    assert not supplier.search(OptionKind.FLIGHT, origin="BLR", destination="GOI", date=date(2026, 12, 4))
    found = supplier.search(OptionKind.FLIGHT, origin="BLR", destination="GOI", date=date(2026, 12, 11))
    assert by_title(found, "6E 512").price_paise == rupees(6200)


def test_a_pinned_anchor_does_not_move():
    supplier = SimulatedSupplier(anchor=F, today=lambda: date(2030, 1, 1))

    assert supplier.anchor == F


# ---- a swap is priced as a change, and what the supplier owes is tracked ----------------------------


def test_cancelling_as_a_change_uses_the_change_fee(supplier):
    flight = by_title(flights(supplier, "BLR", "GOI", 0), "6E 512")

    outcome = supplier.cancel(book(supplier, flight), as_change=True)

    assert outcome == {"fee_paise": rupees(700), "refund_paise": rupees(6200 - 700)}


def test_the_refund_owed_is_paid_out_once_and_only_for_that_booking(supplier):
    flight = by_title(flights(supplier, "BLR", "GOI", 0), "6E 512")
    booking = book(supplier, flight)
    supplier.cancel(booking)

    assert supplier.pay_refund(booking.supplier_ref) == rupees(6200 - 1500)
    assert supplier.pay_refund(booking.supplier_ref) == 0
    assert supplier.pay_refund("SIM-UNKNOWN") == 0


def test_an_airline_cancellation_owes_the_full_fare(supplier):
    flight = by_title(flights(supplier, "BLR", "GOI", 0), "6E 512")
    booking = book(supplier, flight)
    supplier.airline_cancel(booking)

    assert supplier.pay_refund(booking.supplier_ref) == rupees(6200)


def test_night_cancellations_add_up_in_what_is_owed(supplier):
    sea_breeze = by_title(supplier.search(OptionKind.STAY, city="goa", check_in=F, check_out=day(3)), "Sea Breeze")
    booking = book(supplier, sea_breeze)
    supplier.cancel(booking, nights=[F.isoformat()])
    supplier.cancel(booking, nights=[day(1).isoformat()])

    assert supplier.pay_refund(booking.supplier_ref) == 2 * rupees(4700)


def test_the_composite_passes_as_change_down_and_follows_the_simulated_anchor():
    simulated = SimulatedSupplier(anchor=F)
    composite = CompositeSupplier(simulated, simulated)
    flight = by_title(simulated.search(OptionKind.FLIGHT, origin="BLR", destination="GOI", date=F), "6E 512")
    booking = SupplierBooking(flight, simulated.book(flight, "s")["supplier_ref"])

    assert composite.cancel(booking, as_change=True)["fee_paise"] == rupees(700)
    assert composite.anchor == F


def test_an_unknown_place_names_the_places_that_can_be_searched(supplier):
    # The model retries an unknown city until its tool budget runs out unless it is told what exists.
    with pytest.raises(UnknownPlace, match="Goa") as raised:
        flights(supplier, "BLR", "Shimla", 0)
    assert "Shimla" in str(raised.value) and "Dubai" in str(raised.value)
