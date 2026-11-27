from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from nomad_mcp.constants import Action, OptionKind
from nomad_mcp.itinerary import (
    ItineraryBooking,
    Rule,
    check_itinerary,
    new_violations,
)

IST = ZoneInfo("Asia/Kolkata")
DUBAI = ZoneInfo("Asia/Dubai")
FRIDAY = date(2026, 12, 4)  # the finale's F


def at(day_offset: int, hour: int, minute: int = 0, tz=IST) -> datetime:
    day = FRIDAY + timedelta(days=day_offset)
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz)


def flight(booking_id, start, end, origin="BLR", destination="GOI", international=False):
    return ItineraryBooking(
        booking_id, OptionKind.FLIGHT, f"flight {booking_id}", start, end,
        attrs={"origin": origin, "destination": destination, "international": international},
    )


def stay(nights_offsets, fee=80_000, key="per_night_cancel_fee_paise"):
    nights = [(FRIDAY + timedelta(days=n)).isoformat() for n in nights_offsets]
    return ItineraryBooking(
        "stay", OptionKind.STAY, "Sea Breeze Candolim", at(min(nights_offsets), 14),
        at(max(nights_offsets) + 1, 11), attrs={"nights": nights}, policy={key: fee},
    )


def activity(booking_id, start, fee=30_000):
    return ItineraryBooking(
        booking_id, OptionKind.ACTIVITY, "Kayaking", start, start + timedelta(hours=2),
        timezone="Asia/Kolkata", policy={"cancel_fee_paise": fee},
    )


def outbound(day_offset=0):
    return flight("out", at(day_offset, 7, 10), at(day_offset, 8, 40))


def return_flight():
    return flight("back", at(3, 18), at(3, 19, 30), origin="GOI", destination="BLR")


FINALE_SAY = (
    "Moving the flight to Saturday leaves Friday's hotel night unused. "
    "Cancel it for an eight hundred rupee fee, or keep it?"
)


def test_finale_knock_on_say_is_exact():
    violations = check_itinerary([outbound(1), stay([0, 1, 2])])
    assert len(violations) == 1
    violation = violations[0]
    assert violation.rule == Rule.STAY_NIGHTS_MATCH_FLIGHTS
    assert violation.say == FINALE_SAY
    assert violation.resolution.action == Action.CANCEL_NIGHTS
    assert violation.resolution.booking_id == "stay"
    assert violation.resolution.nights == (FRIDAY.isoformat(),)


def test_no_violation_when_nights_fit_flights():
    assert check_itinerary([outbound(0), stay([0, 1, 2]), return_flight()]) == []


def test_night_on_return_day_is_flagged():
    violations = check_itinerary([outbound(0), stay([0, 1, 2, 3]), return_flight()])
    assert len(violations) == 1
    assert violations[0].resolution.nights == ((FRIDAY + timedelta(days=3)).isoformat(),)
    assert "flight home leaves on Monday" in violations[0].say


def test_late_nights_not_flagged_without_return_flight():
    assert check_itinerary([outbound(0), stay([0, 1, 2, 3, 4])]) == []


def test_multiple_early_nights_use_plural_phrasing():
    violations = check_itinerary([outbound(2), stay([0, 1, 2])])
    assert "Friday's and Saturday's hotel nights unused. Cancel them for" in violations[0].say


def test_fee_falls_back_to_cancel_fee_and_zero_fee_wording():
    fallback = check_itinerary([outbound(1), stay([0, 1], key="cancel_fee_paise")])
    assert "an eight hundred rupee fee" in fallback[0].say
    free = check_itinerary([outbound(1), stay([0, 1], fee=0)])
    assert "Cancel it at no charge, or keep it?" in free[0].say


def test_article_is_a_before_consonant_words():
    violations = check_itinerary([outbound(1), stay([0, 1], fee=50_000)])
    assert "for a five hundred rupee fee" in violations[0].say


def test_removed_and_added_bookings_are_judged_without_mutating_input():
    bookings = [outbound(0), stay([0, 1, 2])]
    assert check_itinerary(bookings) == []
    after = check_itinerary(bookings, removed_ids={"out"}, added=[flight("out2", at(1, 7, 10), at(1, 8, 40))])
    assert len(after) == 1
    assert len(bookings) == 2


def test_new_violations_ignores_existing_ones():
    before = check_itinerary([outbound(1), stay([0, 1, 2])])
    assert new_violations(before, before) == []
    assert new_violations([], before) == before


def test_activity_before_arrival_buffer_is_flagged_with_cancel_resolution():
    too_early = activity("kayak", at(0, 9, 30))  # arrives 08:40, needs 10:40
    violations = check_itinerary([outbound(0), too_early])
    assert violations[0].rule == Rule.ACTIVITY_INSIDE_STAY
    assert violations[0].resolution.action == Action.CANCEL
    assert "for a three hundred rupee fee" in violations[0].say


def test_activity_exactly_two_hours_after_arrival_is_ok():
    assert check_itinerary([outbound(0), activity("kayak", at(0, 10, 40))]) == []


def test_activity_after_return_departure_is_flagged_but_before_is_ok():
    assert check_itinerary([outbound(0), return_flight(), activity("a", at(3, 17, 59))]) == []
    late = check_itinerary([outbound(0), return_flight(), activity("a", at(3, 18))])
    assert [v.rule for v in late] == [Rule.ACTIVITY_INSIDE_STAY]


def test_domestic_connection_needs_sixty_minutes():
    first = flight("a", at(0, 6), at(0, 8), "BLR", "HYD")
    ok = flight("b", at(0, 9), at(0, 11), "HYD", "DEL")
    short = flight("c", at(0, 8, 59), at(0, 11), "HYD", "DEL")
    assert check_itinerary([first, ok]) == []
    violations = check_itinerary([first, short])
    assert [v.rule for v in violations] == [Rule.MIN_CONNECTION]
    assert "59 minutes" in violations[0].say
    assert violations[0].resolution is None


def test_international_connection_needs_ninety_minutes():
    first = flight("a", at(0, 6), at(0, 8), "BLR", "BOM")
    leg = lambda hour, minute: flight("b", at(0, hour, minute), at(0, 14), "BOM", "DXB", True)
    assert check_itinerary([first, leg(9, 29)])[0].rule == Rule.MIN_CONNECTION
    assert check_itinerary([first, leg(9, 30)]) == []


def test_flights_far_apart_are_not_a_connection():
    there = flight("a", at(0, 7), at(0, 9), "BLR", "GOI")
    back = flight("b", at(3, 18), at(3, 19), "GOI", "BLR")
    assert check_itinerary([there, back]) == []


def test_naive_datetime_is_reported_and_skipped_by_other_rules():
    naive = ItineraryBooking("n", OptionKind.FLIGHT, "naive", datetime(2026, 12, 4, 7), datetime(2026, 12, 4, 9))
    violations = check_itinerary([naive, stay([0])])
    assert [v.rule for v in violations] == [Rule.TIMEZONES]
    assert violations[0].booking_ids == ("n",)


def test_arrival_date_uses_destination_local_zone():
    # Departs BLR 23:30 IST, lands DXB 02:15 next day: the first hotel night is the next date.
    late = flight("out", at(0, 23, 30), at(1, 2, 15, DUBAI), "BLR", "DXB", True)
    assert [v.rule for v in check_itinerary([late, stay([0, 1])])] == [Rule.STAY_NIGHTS_MATCH_FLIGHTS]
    assert check_itinerary([late, stay([1, 2])]) == []


def test_activity_say_uses_local_time():
    utc_activity = ItineraryBooking(
        "k", OptionKind.ACTIVITY, "Kayaking", at(0, 9, 30).astimezone(timezone.utc),
        at(0, 11, 30).astimezone(timezone.utc), timezone="Asia/Kolkata",
    )
    violations = check_itinerary([outbound(0), utc_activity])
    assert "9:30 in the morning" in violations[0].say


def test_bad_inputs_fail_loudly():
    with pytest.raises(ValueError):
        ItineraryBooking("", OptionKind.STAY, "x", at(0, 1), at(0, 2))
    with pytest.raises(ValueError):
        ItineraryBooking("x", "spaceship", "x", at(0, 1), at(0, 2))
    with pytest.raises(ValueError):
        check_itinerary([outbound(0), outbound(0)])
    with pytest.raises(ValueError):
        check_itinerary(None)
    bad = stay([0])
    bad = ItineraryBooking("stay", OptionKind.STAY, "x", at(0, 1), at(0, 2), attrs={"nights": ["nope"]})
    with pytest.raises(ValueError):
        check_itinerary([outbound(0), bad])


def test_violation_to_dict_is_json_shaped():
    payload = check_itinerary([outbound(1), stay([0, 1])])[0].to_dict()
    assert payload["resolution"] == {
        "action": Action.CANCEL_NIGHTS, "booking_id": "stay", "nights": [FRIDAY.isoformat()],
    }
