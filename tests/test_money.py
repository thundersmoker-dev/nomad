from decimal import Decimal

import pytest

from nomad_mcp.money import amount_words, fmt_inr, require_paise, rupees


class TestRupees:
    def test_whole_rupees_become_paise(self):
        assert rupees(6200) == 620_000

    def test_decimal_and_string_with_paise(self):
        assert rupees(Decimal("6200.50")) == 620_050
        assert rupees("0.05") == 5

    def test_whole_float_from_json_is_accepted(self):
        assert rupees(50000.0) == 5_000_000

    def test_fractional_float_is_refused(self):
        with pytest.raises(ValueError):
            rupees(0.1)

    def test_fraction_of_a_paisa_is_refused(self):
        with pytest.raises(ValueError):
            rupees("1.005")

    @pytest.mark.parametrize("bad", [True, None])
    def test_non_numbers_are_refused(self, bad):
        with pytest.raises(TypeError):
            rupees(bad)

    def test_garbage_string_is_refused(self):
        with pytest.raises(ValueError):
            rupees("six thousand")


class TestRequirePaise:
    def test_accepts_positive_int(self):
        assert require_paise(5, "x") == 5

    @pytest.mark.parametrize("bad", [1.5, "5", True, None])
    def test_rejects_non_int(self, bad):
        with pytest.raises(TypeError):
            require_paise(bad, "x")

    def test_zero_only_when_allowed(self):
        with pytest.raises(ValueError):
            require_paise(0, "x")
        assert require_paise(0, "x", allow_zero=True) == 0

    def test_negative_is_refused_even_when_zero_allowed(self):
        with pytest.raises(ValueError):
            require_paise(-1, "x", allow_zero=True)


class TestFmtInr:
    @pytest.mark.parametrize(
        ("paise", "expected"),
        [
            (0, "₹0"),
            (50_000, "₹500"),
            (620_000, "₹6,200"),
            (5_000_000, "₹50,000"),
            (12_000_000, "₹1,20,000"),
            (1_234_567_800, "₹1,23,45,678"),
            (620_050, "₹6,200.50"),
            (5, "₹0.05"),
            (-620_000, "-₹6,200"),
        ],
    )
    def test_indian_grouping(self, paise, expected):
        assert fmt_inr(paise) == expected

    def test_float_is_refused(self):
        with pytest.raises(TypeError):
            fmt_inr(6200.0)


class TestAmountWords:
    @pytest.mark.parametrize(
        ("paise", "expected"),
        [
            (0, "zero rupees"),
            (100, "one rupee"),
            (620_000, "six thousand two hundred rupees"),
            (5_000_000, "fifty thousand rupees"),
            (580_000, "five thousand eight hundred rupees"),
            (2_390_000, "twenty-three thousand nine hundred rupees"),
            (1_800_000, "eighteen thousand rupees"),
            (230_000, "two thousand three hundred rupees"),
            (12_000_000, "one lakh twenty thousand rupees"),
            (10_000_000, "one lakh rupees"),
            (1_000_000_000, "one crore rupees"),
            (1_234_567_800, "one crore twenty-three lakh forty-five thousand six hundred seventy-eight rupees"),
            (100_000_000_000, "one hundred crore rupees"),
            (5_000, "fifty rupees"),
            (5_050, "fifty rupees and fifty paise"),
            (50, "fifty paise"),
            (101, "one rupee and one paise"),
            (10_100, "one hundred one rupees"),
        ],
    )
    def test_words(self, paise, expected):
        assert amount_words(paise) == expected

    def test_negative_is_refused(self):
        with pytest.raises(ValueError):
            amount_words(-1)

    def test_float_is_refused(self):
        with pytest.raises(TypeError):
            amount_words(100.0)
