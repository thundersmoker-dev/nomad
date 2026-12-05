from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from nomad_mcp.constants import OptionKind
from nomad_mcp.recommend import (
    Candidate,
    RecommendProfile,
    Wants,
    parse_wants,
    recommend,
)

IST = ZoneInfo("Asia/Kolkata")


def flight(option_id, hour, price, airline="IndiGo", minute=0):
    return Candidate(
        option_id, OptionKind.FLIGHT, f"{airline} {option_id}", price,
        datetime(2026, 12, 4, hour, minute, tzinfo=IST), {"airline": airline},
    )


def stay(option_id, price, beach):
    return Candidate(
        option_id, OptionKind.STAY, option_id, price,
        datetime(2026, 12, 4, 14, tzinfo=IST), {"beach_facing": beach},
    )


def points(ranked, option_id):
    option = next(r for r in ranked if r.option_id == option_id)
    return {part.reason: part.points for part in option.parts if part.points}


FLIGHTS = [
    flight("indigo", 7, 620_000),
    flight("airindia", 9, 690_000, "Air India", 40),
    flight("akasa", 23, 490_000, "Akasa", 55),
]
PLENTY = 5_000_000


def test_time_of_day_match_adds_fifty():
    ranked = recommend(FLIGHTS, spendable_paise=PLENTY, wants=Wants(time_of_day="morning"))
    assert [r.option_id for r in ranked][:2] == ["indigo", "airindia"]
    assert 50 in points(ranked, "indigo").values()
    assert 50 not in points(ranked, "akasa").values()


def test_red_eye_penalty_only_when_profile_asks():
    plain = recommend(FLIGHTS, spendable_paise=PLENTY)
    avoiding = recommend(FLIGHTS, spendable_paise=PLENTY, profile=RecommendProfile(no_red_eye=True))
    assert -40 not in points(plain, "akasa").values()
    assert -40 in points(avoiding, "akasa").values()
    assert avoiding[-1].option_id == "akasa"


def test_loyalty_bonus_matches_airline_case_insensitively():
    ranked = recommend(
        FLIGHTS, spendable_paise=PLENTY, profile=RecommendProfile(loyalty={"air india": "AI123"})
    )
    assert 10 in points(ranked, "airindia").values()
    assert 10 not in points(ranked, "indigo").values()


def test_beach_facing_bonus_only_when_asked():
    stays = [stay("casa", 1_200_000, False), stay("seabreeze", 1_650_000, True)]
    asked = recommend(stays, spendable_paise=PLENTY, wants=Wants(beach_facing=True))
    not_asked = recommend(stays, spendable_paise=PLENTY)
    assert asked[0].option_id == "seabreeze" and 20 in points(asked, "seabreeze").values()
    assert not_asked[0].option_id == "casa"


def test_price_part_compares_with_runner_up_and_top_pick():
    ranked = recommend(FLIGHTS[:2], spendable_paise=PLENTY, wants=Wants(time_of_day="morning"))
    winner, other = ranked
    assert winner.parts[-1].reason == "₹700 less than the runner-up"
    assert other.parts[-1].reason == "₹700 more than the top pick"
    assert winner.parts[-1].points == 0


def test_equal_prices_and_single_option():
    same = recommend([flight("a", 7, 100), flight("b", 8, 100)], spendable_paise=PLENTY)
    assert same[0].parts[-1].reason == "same price as the runner-up"
    only = recommend([flight("a", 7, 100)], spendable_paise=PLENTY)
    assert all("runner-up" not in part.reason for part in only[0].parts)


def test_over_budget_options_stay_listed_after_affordable_with_shortfall():
    taj = stay("taj", 4_200_000, True)  # 3 nights x 14,000
    cheap = stay("casa", 1_200_000, False)
    ranked = recommend([taj, cheap], spendable_paise=2_000_000, wants=Wants(beach_facing=True))
    assert [r.option_id for r in ranked] == ["casa", "taj"]
    assert ranked[1].shortfall_paise == 2_200_000
    assert ranked[1].label == "₹22,000 over what's left"
    assert ranked[0].shortfall_paise == 0 and ranked[0].label == ""


def test_exact_spendable_is_affordable():
    ranked = recommend([flight("a", 7, 100)], spendable_paise=100)
    assert ranked[0].shortfall_paise == 0


def test_ranking_is_deterministic_and_input_order_independent():
    first = recommend(FLIGHTS, spendable_paise=PLENTY, wants=Wants(time_of_day="morning"))
    second = recommend(list(reversed(FLIGHTS)), spendable_paise=PLENTY, wants=Wants(time_of_day="morning"))
    assert first == second


def test_parse_wants():
    assert parse_wants(None) == Wants()
    assert parse_wants("a morning flight") == Wants(time_of_day="morning")
    assert parse_wants("beach facing hotel") == Wants(beach_facing=True)


def test_price_and_time_preferences_change_the_ranking():
    early = flight("early", 6, 420_000)
    cheaper = flight("cheaper", 9, 526_500)
    expensive = flight("expensive", 10, 830_400)
    ranked = recommend(
        [expensive, early, cheaper], spendable_paise=2_000_000,
        wants=parse_wants("cheap and not too early"),
    )
    assert [r.option_id for r in ranked] == ["cheaper", "expensive", "early"]
    assert any(p.points > 0 and "remaining budget" in p.reason for p in ranked[0].parts)


def test_bad_inputs_fail_loudly():
    with pytest.raises(ValueError):
        recommend(FLIGHTS, spendable_paise=-1)
    with pytest.raises(ValueError):
        recommend(FLIGHTS, spendable_paise=1.5)
    with pytest.raises(ValueError):
        recommend([FLIGHTS[0], FLIGHTS[0]], spendable_paise=PLENTY)
    with pytest.raises(ValueError):
        recommend(FLIGHTS, spendable_paise=PLENTY, wants=Wants(time_of_day="teatime"))
    with pytest.raises(ValueError):
        recommend(None, spendable_paise=PLENTY)
    with pytest.raises(ValueError):
        Candidate("x", OptionKind.FLIGHT, "x", 1, datetime(2026, 12, 4, 7))
    with pytest.raises(ValueError):
        Candidate("x", OptionKind.FLIGHT, "x", -1, datetime(2026, 12, 4, 7, tzinfo=IST))

def test_avoid_overnight_prefers_the_affordable_daytime_connection():
    from dataclasses import replace

    night = replace(flight("night", 10, 500_000), attrs={"layovers": [{"minutes": 460, "overnight": True}]})
    day = replace(flight("day", 9, 720_000), attrs={"layovers": [{"minutes": 100, "overnight": False}]})
    wants = parse_wants("avoid an overnight layover")
    result = recommend([night, day], spendable_paise=1_000_000, wants=wants)
    assert result[0].option_id == "day"
    assert any("overnight" in p.reason for p in result[0].parts)
    assert recommend([night, day], spendable_paise=600_000, wants=wants)[0].option_id == "night"
