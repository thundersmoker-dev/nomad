import pytest
from hypothesis import given, strategies as st

from nomad_mcp.money import amount_words, fmt_inr
from nomad_mcp.voice.checker import (
    MISQUOTE_PAISE,
    check,
    extract_amounts,
    plant_misquote,
    spoken_rupees,
)


def paise_of(text):
    return [a.paise for a in extract_amounts(text)]


@pytest.mark.parametrize(
    "text, expected",
    [
        ("It costs ₹6,200 today", [620000]),
        ("₹6200", [620000]),
        ("Rs 6,200.50 total", [620050]),
        ("Rs. 6,200", [620000]),
        ("INR 1,20,000", [12000000]),
        ("6200 rupees", [620000]),
        ("1 rupee", [100]),
        ("₹2 lakh", [20000000]),
        ("1.5 lakh rupees", [15000000]),
        ("₹3 crore", [3000000000]),
        ("₹6k", [600000]),
        ("50 paise", [50]),
        ("six thousand two hundred rupees", [620000]),
        ("one lakh twenty thousand rupees", [12000000]),
        ("one crore rupees", [1000000000]),
        ("fifty thousand rupees and fifty paise", [5000050]),
        ("twenty-three thousand nine hundred rupees", [2390000]),
        ("one hundred and fifty rupees", [15000]),
        ("fifteen rupees", [1500]),
        ("fifty rupees", [5000]),
        ("fifty paise", [50]),
        ("Six Thousand Two Hundred Rupees", [620000]),
    ],
)
def test_extract(text, expected):
    assert paise_of(text) == expected


def test_fifteen_is_not_fifty():
    assert paise_of("fifteen rupees") != paise_of("fifty rupees")
    assert not check("fifteen rupees", {5000}).ok
    assert check("fifty rupees", {5000}).ok


@pytest.mark.parametrize(
    "text",
    [
        "Your flight leaves at 7:10 in the morning",
        "Ten minutes from the airport",
        "Saturday, 12 December",
        "3 nights, 2 guests, room 4000",
        "Flight 6E 512",
        "seven ten in the morning",
        "fifty thousand",
        "twenty thirty",
        "",
    ],
)
def test_ignores_non_money(text):
    assert extract_amounts(text) == []


def test_invalid_word_sequences_use_longest_valid_tail():
    assert paise_of("five six rupees") == [600]
    assert paise_of("thousand rupees") == [100000]
    assert paise_of("twenty thirty rupees") == [3000]


def test_amount_inside_long_sentence():
    text = (
        "Okay, I found IndiGo 6E 512 leaving at 7:10 in the morning on Friday, 11 December for "
        "₹6,200 and the stay is 3 nights, which is ten minutes from the beach."
    )
    assert paise_of(text) == [620000]


def test_multiple_amounts_in_order_and_mixed_forms():
    text = "Flight ₹6,200 (six thousand two hundred rupees), hotel 12000 rupees, fee Rs 500."
    assert paise_of(text) == [620000, 620000, 1200000, 50000]


def test_span_and_raw():
    text = "Pay ₹6,200 now"
    (amount,) = extract_amounts(text)
    assert text[slice(*amount.span)] == amount.raw == "₹6,200"


def test_word_span_covers_paise_clause():
    text = "That is fifty rupees and fifty paise only"
    (amount,) = extract_amounts(text)
    assert amount.raw == "fifty rupees and fifty paise"
    assert amount.paise == 5050


def test_check_matched_and_unmatched():
    result = check("₹6,200 plus ₹7,200", {620000})
    assert not result.ok
    assert [a.paise for a in result.matched] == [620000]
    assert [a.paise for a in result.unmatched] == [720000]


def test_check_no_amounts_is_ok():
    assert check("Sounds good, shall I book it?", set()).ok


def test_check_empty_allowed_blocks_any_amount():
    assert not check("₹1", set()).ok


def test_third_decimal_never_matches_whole_amount():
    assert not check("₹6200.004", {620000}).ok


def test_input_validation():
    with pytest.raises(TypeError):
        extract_amounts(None)
    with pytest.raises(TypeError):
        check(5, set())
    with pytest.raises(TypeError):
        check("₹5", None)
    with pytest.raises(TypeError):
        check("₹5", "500")


@pytest.mark.parametrize(
    "text, expected",
    [
        ("It is ₹6,200 total", "It is ₹7,200 total"),
        ("Rs 6,200 total", "Rs 7,200 total"),
        ("6200 rupees", "7200 rupees"),
        ("₹6,200.50", "₹7,200.50"),
        ("six thousand two hundred rupees", "seven thousand two hundred rupees"),
        ("₹50,000 budget and ₹6,200 flight", "₹51,000 budget and ₹6,200 flight"),
        ("₹2 lakh", "₹2,01,000"),
    ],
)
def test_plant_misquote_keeps_form(text, expected):
    assert plant_misquote(text) == expected


def test_plant_misquote_without_amount_is_unchanged():
    assert plant_misquote("no money here at 7:10") == "no money here at 7:10"


def test_planted_misquote_is_blocked_by_checker():
    said = "Total is ₹6,200."
    assert check(said, {620000}).ok
    assert not check(plant_misquote(said), {620000}).ok


@given(st.integers(min_value=1, max_value=10**11))
def test_words_roundtrip(paise):
    assert paise_of(amount_words(paise)) == [paise]


@given(st.integers(min_value=1, max_value=10**11))
def test_digits_roundtrip(paise):
    assert paise_of(fmt_inr(paise)) == [paise]


@given(st.integers(min_value=1, max_value=10**11))
def test_misquote_roundtrip_adds_exactly_1000(paise):
    for written in (fmt_inr(paise), amount_words(paise)):
        assert paise_of(plant_misquote(written)) == [paise + MISQUOTE_PAISE]


# ---- the ways people write and say rupees that used to slip past the checker ----------------------


@pytest.mark.parametrize(
    "text, rupees",
    [
        ("twelve hundred rupees", 1200),
        ("fifteen hundred rupees", 1500),
        ("sixty two hundred rupees", 6200),
        ("sixty-two hundred rupees", 6200),
        ("two and a half thousand rupees", 2500),
        ("one and a half lakh rupees", 150000),
        ("half a lakh rupees", 50000),
        ("a thousand rupees", 1000),
        ("a hundred rupees", 100),
        ("rupees 9999", 9999),
        ("Rupees nine thousand nine hundred", 9900),
        ("rupees 99,999", 99999),
        ("Rs9999", 9999),
        ("9,999/-", 9999),
        ("9999₹", 9999),
        ("9,999 ₹", 9999),
        ("9999 bucks", 9999),
        ("eight thousand, eight hundred rupees", 8800),
        ("six thousand, two hundred rupees", 6200),
        ("1 lakh 20 thousand rupees", 120000),
        ("2 lakh 5 thousand 500 rupees", 205500),
        ("zero rupees", 0),
    ],
)
def test_forms_that_used_to_be_ignored_or_misread_are_read_correctly(text, rupees):
    assert paise_of(text) == [rupees * 100]


@pytest.mark.parametrize(
    "text, allowed_rupees",
    [
        ("That fee is eight thousand, eight hundred rupees.", 800),  # read as 8,800, not 800
        ("six thousand, two hundred rupees", 200),
        ("It is twelve hundred rupees", 6200),
    ],
)
def test_a_misread_can_no_longer_match_a_receipt_it_does_not_belong_to(text, allowed_rupees):
    assert not check(text, {allowed_rupees * 100}).ok


def test_a_time_before_a_rupee_sign_is_not_the_amount():
    assert paise_of("The flight leaves at 7:10 ₹6,200 only") == [620000]


def test_a_count_after_the_marker_is_not_part_of_the_amount():
    assert paise_of("That is eleven thousand rupees 2 nights") == [1100000]
    assert paise_of("Casa is 4,000 rupees 3 nights") == [400000]


@pytest.mark.parametrize("text", ["a few rupees are enough", "Rupees are the currency of India"])
def test_rupee_words_with_no_number_are_not_amounts(text):
    assert extract_amounts(text) == []


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Plan Goa, Friday to Monday, budget fifty thousand", {50000}),
        ("my budget is 50k", {50000}),
        ("make it 5 lakh", {500000}),
        ("budget is 1.5 lakh", {150000}),
        ("sixty-two hundred", {6200}),
    ],
)
def test_spoken_rupees_finds_what_the_traveller_said_with_or_without_a_marker(text, expected):
    assert expected <= spoken_rupees(text)


def test_spoken_rupees_does_not_invent_the_figure_an_agent_would_like():
    assert 10_000_000 not in spoken_rupees("book the seven ten flight")
    assert 100000 not in spoken_rupees("budget is 1.5 lakh")  # the lakh belongs to the 1.5
