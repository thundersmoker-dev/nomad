from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from nomad_mcp.speech import both_forms, phonetic, say_date, say_time

IST = timezone(timedelta(hours=5, minutes=30))


def at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 12, hour, minute, tzinfo=IST)


class TestSayDate:
    def test_datetime(self):
        assert say_date(at(7, 10)) == "Saturday, 12 December"

    def test_plain_date_without_leading_zero(self):
        assert say_date(date(2026, 12, 4)) == "Friday, 4 December"

    def test_naive_datetime_is_refused(self):
        with pytest.raises(ValueError):
            say_date(datetime(2026, 12, 12, 7, 10))

    def test_other_types_are_refused(self):
        with pytest.raises(TypeError):
            say_date("2026-12-12")


class TestSayTime:
    @pytest.mark.parametrize(
        ("hour", "minute", "expected"),
        [
            (7, 10, "7:10 in the morning"),
            (9, 40, "9:40 in the morning"),
            (9, 0, "9 in the morning"),
            (13, 5, "1:05 in the afternoon"),
            (18, 30, "6:30 in the evening"),
            (23, 55, "11:55 at night"),
            (0, 30, "12:30 at night"),
            (12, 0, "noon"),
            (0, 0, "midnight"),
        ],
    )
    def test_time_of_day(self, hour, minute, expected):
        assert say_time(at(hour, minute)) == expected

    def test_speaks_the_wall_clock_of_its_own_zone(self):
        dubai = datetime(2026, 12, 12, 23, 55, tzinfo=timezone(timedelta(hours=4)))
        assert say_time(dubai) == "11:55 at night"

    def test_naive_is_refused(self):
        with pytest.raises(ValueError):
            say_time(datetime(2026, 12, 12, 7, 10))

    def test_utc_is_aware(self):
        assert say_time(datetime(2026, 12, 12, 1, 40, tzinfo=UTC)) == "1:40 at night"


class TestPhonetic:
    def test_letters_and_digits(self):
        assert phonetic("PQ7") == "P for Papa, Q for Quebec, 7"

    def test_lowercase_and_spaces_are_normalised(self):
        assert phonetic("p q") == "P for Papa, Q for Quebec"

    @pytest.mark.parametrize("bad", ["", "   ", "AB-1"])
    def test_unspellable_codes_are_refused(self, bad):
        with pytest.raises(ValueError):
            phonetic(bad)


def test_both_forms():
    assert both_forms(620_000) == "₹6,200 (six thousand two hundred rupees)"
