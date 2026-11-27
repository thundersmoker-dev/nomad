"""Text meant to be spoken aloud: dates, times, codes and amounts the way a person says them."""

from __future__ import annotations

from datetime import date, datetime

from nomad_mcp.money import amount_words, fmt_inr

_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_MONTHS = (
    "January February March April May June July August September October November December"
).split()
_NATO = {
    "A": "Alpha", "B": "Bravo", "C": "Charlie", "D": "Delta", "E": "Echo", "F": "Foxtrot",
    "G": "Golf", "H": "Hotel", "I": "India", "J": "Juliet", "K": "Kilo", "L": "Lima",
    "M": "Mike", "N": "November", "O": "Oscar", "P": "Papa", "Q": "Quebec", "R": "Romeo",
    "S": "Sierra", "T": "Tango", "U": "Uniform", "V": "Victor", "W": "Whiskey", "X": "X-ray",
    "Y": "Yankee", "Z": "Zulu",
}  # fmt: skip
_NOON_HOUR = 12
_MORNING_START, _AFTERNOON_START, _EVENING_START, _NIGHT_START = 5, 12, 17, 21


def say_date(value: date | datetime) -> str:
    """'Saturday, 12 December' (no year: trips are always in the near future)."""
    if isinstance(value, datetime):
        _require_aware(value)
    elif not isinstance(value, date):
        raise TypeError(f"expected a date or datetime, got {value!r}")
    return f"{_WEEKDAYS[value.weekday()]}, {value.day} {_MONTHS[value.month - 1]}"


def say_time(value: datetime) -> str:
    """'7:10 in the morning', '11:55 at night', 'noon'. Uses the wall clock of `value`'s own zone."""
    if not isinstance(value, datetime):
        raise TypeError(f"expected a datetime, got {value!r}")
    _require_aware(value)
    hour, minute = value.hour, value.minute
    if minute == 0 and hour == _NOON_HOUR:
        return "noon"
    if minute == 0 and hour == 0:
        return "midnight"
    clock = f"{hour % 12 or 12}" if minute == 0 else f"{hour % 12 or 12}:{minute:02d}"
    return f"{clock} {_period_of_day(hour)}"


def phonetic(code: str) -> str:
    """'PQ7' -> 'P for Papa, Q for Quebec, 7' so a booking reference survives a bad speaker."""
    if not isinstance(code, str) or not code.strip():
        raise ValueError("code must be a non-empty string")
    parts = []
    for char in code.upper():
        if char.isspace():
            continue
        if char in _NATO:
            parts.append(f"{char} for {_NATO[char]}")
        elif char.isdigit():
            parts.append(char)
        else:
            raise ValueError(f"cannot spell {char!r} in code {code!r}")
    return ", ".join(parts)


def both_forms(paise: int) -> str:
    """'₹6,200 (six thousand two hundred rupees)': digits for the screen, words for the ear."""
    return f"{fmt_inr(paise)} ({amount_words(paise)})"


def _period_of_day(hour: int) -> str:
    if _MORNING_START <= hour < _AFTERNOON_START:
        return "in the morning"
    if _AFTERNOON_START <= hour < _EVENING_START:
        return "in the afternoon"
    if _EVENING_START <= hour < _NIGHT_START:
        return "in the evening"
    return "at night"


def _require_aware(value: datetime) -> None:
    # Naive times would be silently read in the server's zone, which is never the traveller's.
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"datetime must be timezone-aware, got {value!r}")
