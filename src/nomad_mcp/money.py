"""Money is integer paise everywhere; this module is the only place that converts or words it."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

PAISE_PER_RUPEE = 100
_RUPEE_SIGN = "₹"
_CRORE = 10_000_000
_LAKH = 100_000

_ONES = (
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
    "fifteen sixteen seventeen eighteen nineteen"
).split()
_TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()


def require_paise(value: object, name: str, *, allow_zero: bool = False) -> int:
    """Return `value` if it is a plain int paise amount (positive, or zero when allowed)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer number of paise, got {value!r}")
    if value < 0 or (value == 0 and not allow_zero):
        raise ValueError(f"{name} must be {'non-negative' if allow_zero else 'positive'}, got {value}")
    return value


def rupees(value: int | str | Decimal | float) -> int:
    """Convert rupees to paise. Floats are refused unless they are whole numbers (JSON 50000.0)."""
    if isinstance(value, bool) or value is None:
        raise TypeError(f"rupees must be a number, got {value!r}")
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError(f"refusing fractional float rupees {value!r}; pass a str or Decimal")
        value = int(value)
    try:
        exact = Decimal(value)
    except (InvalidOperation, TypeError, ValueError) as error:
        raise ValueError(f"not a rupee amount: {value!r}") from error
    paise = exact * PAISE_PER_RUPEE
    if not exact.is_finite() or paise != paise.to_integral_value():
        raise ValueError(f"rupee amount {value!r} has fractions of a paisa")
    return int(paise)


def fmt_inr(paise: int) -> str:
    """'₹6,200', '₹1,20,000', '₹6,200.50' (Indian digit grouping)."""
    _require_int(paise)
    sign = "-" if paise < 0 else ""
    whole, fraction = divmod(abs(paise), PAISE_PER_RUPEE)
    text = f"{sign}{_RUPEE_SIGN}{_indian_group(whole)}"
    return f"{text}.{fraction:02d}" if fraction else text


def amount_words(paise: int) -> str:
    """'six thousand two hundred rupees', 'one lakh twenty thousand rupees and fifty paise'."""
    require_paise(paise, "paise", allow_zero=True)
    whole, fraction = divmod(paise, PAISE_PER_RUPEE)
    rupee_part = f"{_number_words(whole)} {'rupee' if whole == 1 else 'rupees'}"
    if fraction == 0:
        return rupee_part
    paise_part = f"{_number_words(fraction)} paise"
    return paise_part if whole == 0 else f"{rupee_part} and {paise_part}"


def _require_int(value: object) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"paise must be an int, got {value!r}")


def _indian_group(whole: int) -> str:
    digits = str(whole)
    if len(digits) <= 3:
        return digits
    head, last_three = digits[:-3], digits[-3:]
    pairs = []
    while head:
        pairs.append(head[-2:])
        head = head[:-2]
    return ",".join(reversed(pairs)) + "," + last_three


def _below_hundred(n: int) -> str:
    if n < 20:
        return _ONES[n]
    tens, ones = divmod(n, 10)
    return _TENS[tens] if ones == 0 else f"{_TENS[tens]}-{_ONES[ones]}"


def _number_words(n: int) -> str:
    """Indian-system words: crore, lakh, thousand, hundred."""
    crore, rest = divmod(n, _CRORE)
    lakh, rest = divmod(rest, _LAKH)
    thousand, rest = divmod(rest, 1_000)
    hundred, rest = divmod(rest, 100)
    parts = []
    if crore:
        parts.append(f"{_number_words(crore)} crore")
    if lakh:
        parts.append(f"{_below_hundred(lakh)} lakh")
    if thousand:
        parts.append(f"{_below_hundred(thousand)} thousand")
    if hundred:
        parts.append(f"{_ONES[hundred]} hundred")
    if rest:
        parts.append(_below_hundred(rest))
    return " ".join(parts) or "zero"
