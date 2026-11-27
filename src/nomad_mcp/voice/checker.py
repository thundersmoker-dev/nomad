"""Trusted amount checker: every rupee figure the traveller will hear must be receipt-backed.

Only numbers tied to a rupee marker count (₹, Rs, INR, rupee/rupees, "/-", or paise), so times,
dates and counts such as "7:10" or "ten minutes" are ignored. Digits and Indian-English words
(including lakh, crore, "twelve hundred", "two and a half thousand" and paise) are both understood.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import ROUND_UP, Decimal
from fractions import Fraction

from nomad_mcp.money import PAISE_PER_RUPEE, amount_words, fmt_inr

MISQUOTE_PAISE = 1_000 * PAISE_PER_RUPEE

_RUPEE_WORDS = frozenset({"rupee", "rupees"})
_PAISE_WORD = "paise"
_AND = "and"

_ONES = {
    word: value
    for value, word in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
        "fifteen sixteen seventeen eighteen nineteen".split()
    )
}
_TENS = {
    word: value * 10
    for value, word in enumerate("_ _ twenty thirty forty fifty sixty seventy eighty ninety".split())
    if word != "_"
}
_HUNDRED = "hundred"
_ONE = "one"
_ZERO = "zero"
_MULTIPLIERS = {"thousand": 1_000, "lakh": 100_000, "lac": 100_000, "crore": 10_000_000}
_SCALE_WORDS = frozenset({_HUNDRED, *_MULTIPLIERS})
_NUMBER_WORDS = frozenset({*_ONES, *_TENS, *_SCALE_WORDS})
# "k" is only valid glued to digits ("6k"), never as a spoken word.
_DIGIT_MULTIPLIERS = {**_MULTIPLIERS, "k": 1_000}

_NUMBER = r"\d+(?:,\d+)*(?:\.\d+)?"
_SCALE = r"(?:lakhs?|lacs?|crores?|thousand|k)\b"
# "1 lakh 20 thousand 500": scaled terms in a row, then optionally a plain tail; or one plain number.
_QUANTITY = rf"(?:{_NUMBER}\s*{_SCALE}(?:\s+{_NUMBER}\s*{_SCALE})*(?:\s+{_NUMBER})?|{_NUMBER})"
_PREFIX_MARKER = r"(?:₹|\brs\b\.?|\brs(?=\d)|\binr\b|\brupees?\b)"
# A currency sign or "Rs" after a number only counts when no digit follows ("7:10 ₹6,200" is not ₹10).
_SUFFIX_MARKER = r"(?:rupees?\b|(?:rs\b\.?|inr\b|₹|/-)(?!\s*\d)|bucks?\b)"
_DIGIT_AMOUNT = re.compile(
    rf"(?<![\d,.])(?:"
    rf"{_PREFIX_MARKER}\s*(?P<pre>{_QUANTITY})"
    rf"|(?P<suf>{_QUANTITY})\s*{_SUFFIX_MARKER}"
    rf"|(?P<paise>\d+)\s*paise\b"
    rf")",
    re.IGNORECASE,
)
_QUANTITY_TERM = re.compile(rf"({_NUMBER})(?:\s*({_SCALE}))?", re.IGNORECASE)
_BARE_NUMBER = re.compile(rf"(?<![\d,.]){_QUANTITY}", re.IGNORECASE)
_NUMBER_PART = re.compile(_NUMBER)
_WORD_TOKEN = re.compile(r"[a-z]+", re.IGNORECASE)
_JOINER_GAP = re.compile(r"[\s\-,]*")  # "eight thousand, eight hundred" is one number
_SCALED = re.compile(r"lakh|lac|crore|thousand|\d\s*k\b", re.IGNORECASE)
_SMALL_NUMBER_WORD = "|".join([*_ONES, *_TENS])
_HALF_AMOUNT = re.compile(
    rf"\b(?:(?P<whole>(?:{_SMALL_NUMBER_WORD})(?:[\s-]+(?:{_SMALL_NUMBER_WORD}))?)\s+and\s+(?:a\s+)?)?"
    rf"(?:a\s+)?half\s+(?:a\s+)?(?P<mult>hundred|thousand|lakh|lac|crore)\s+rupees?\b",
    re.IGNORECASE,
)
_HALF_MULTIPLIERS = {_HUNDRED: 100, **_MULTIPLIERS}
_A_WORD = "a"


@dataclass(frozen=True)
class Amount:
    paise: int
    span: tuple[int, int]
    raw: str


@dataclass(frozen=True)
class CheckResult:
    ok: bool
    matched: tuple[Amount, ...]
    unmatched: tuple[Amount, ...]


@dataclass(frozen=True)
class _Token:
    word: str
    start: int
    end: int


def extract_amounts(text: str) -> list[Amount]:
    """Every rupee amount in `text`, in the order spoken."""
    _require_text(text)
    halves = _half_amounts(text)
    worded = halves + [a for a in _word_amounts(text) if not _overlaps_any(a, halves)]
    digits = [a for a in _digit_amounts(text) if not _overlaps_any(a, worded)]
    found = worded + digits
    return sorted(found, key=lambda amount: amount.span)


def spoken_rupees(text: str) -> set[int]:
    """Every whole-rupee number in `text`, with or without a rupee marker.

    For checking what the traveller said (a budget "fifty thousand", "50k", "5 lakh"), not what is
    spoken to them, so it needs no marker.
    """
    _require_text(text)
    numbers = {_quantity_paise(match.group(0)) // PAISE_PER_RUPEE for match in _BARE_NUMBER.finditer(text)}
    tokens = _tokens(text)
    for index, token in enumerate(tokens):
        if token.word in _NUMBER_WORDS and not _run_continues(tokens, index, text):
            run = _number_before(tokens, index, text)
            if run is not None and not _follows_digit(text, tokens[run[1]].start):
                numbers.add(run[0])
    return numbers


def _overlaps_any(amount: Amount, others: list[Amount]) -> bool:
    return any(amount.span[0] < other.span[1] and other.span[0] < amount.span[1] for other in others)


def check(text: str, allowed: Iterable[int]) -> CheckResult:
    """Split the amounts in `text` into receipt-backed and unmatched ones."""
    _require_text(text)
    if allowed is None or isinstance(allowed, (str, bytes)):
        raise TypeError("allowed must be a collection of paise amounts")
    allowed_set = frozenset(allowed)
    matched, unmatched = [], []
    for amount in extract_amounts(text):
        (matched if amount.paise in allowed_set else unmatched).append(amount)
    return CheckResult(ok=not unmatched, matched=tuple(matched), unmatched=tuple(unmatched))


def plant_misquote(text: str) -> str:
    """Add ₹1,000 to the first amount, written the same way, to prove the checker blocks it."""
    amounts = extract_amounts(text)
    if not amounts:
        return text
    first = amounts[0]
    wrong = first.paise + MISQUOTE_PAISE
    start, end = first.span
    return text[:start] + _rewrite(first.raw, wrong) + text[end:]


def _require_text(text: object) -> None:
    if not isinstance(text, str):
        raise TypeError(f"text must be a str, got {type(text).__name__}")


# --- digits ---------------------------------------------------------------------------------


def _digit_amounts(text: str) -> list[Amount]:
    amounts = []
    for match in _DIGIT_AMOUNT.finditer(text):
        if match.group("paise") is not None:
            paise = int(match.group("paise"))
        else:
            paise = _quantity_paise(match.group("pre") or match.group("suf"))
        amounts.append(Amount(paise, match.span(), match.group(0)))
    return amounts


def _quantity_paise(quantity: str) -> int:
    """'1 lakh 20 thousand' -> paise: every term is a number with an optional scale, summed."""
    value = Decimal(0)
    for number, scale in _QUANTITY_TERM.findall(quantity):
        term = Decimal(number.replace(",", ""))
        value += term * _DIGIT_MULTIPLIERS[_multiplier_key(scale)] if scale else term
    # Round up so a stray third decimal can never land exactly on a real receipt amount.
    return int((value * PAISE_PER_RUPEE).to_integral_value(rounding=ROUND_UP))


def _multiplier_key(word: str) -> str:
    key = word.lower()
    return key.rstrip("s") if key.rstrip("s") in _DIGIT_MULTIPLIERS else key


# --- words ----------------------------------------------------------------------------------


def _tokens(text: str) -> list[_Token]:
    return [_Token(m.group(0).lower(), m.start(), m.end()) for m in _WORD_TOKEN.finditer(text)]


def _half_amounts(text: str) -> list[Amount]:
    """'two and a half thousand rupees', 'half a lakh rupees'."""
    amounts = []
    for match in _HALF_AMOUNT.finditer(text):
        whole_words = (match.group("whole") or "").replace("-", " ").split()
        whole = _below_hundred(whole_words) if whole_words else 0
        if whole is None:
            continue
        rupees = (Fraction(whole) + Fraction(1, 2)) * _HALF_MULTIPLIERS[match.group("mult").lower()]
        if rupees.denominator != 1:
            continue
        amounts.append(Amount(int(rupees) * PAISE_PER_RUPEE, match.span(), match.group(0)))
    return amounts


def _word_amounts(text: str) -> list[Amount]:
    tokens = _tokens(text)
    amounts: dict[int, Amount] = {}
    for index, token in enumerate(tokens):
        if token.word not in _RUPEE_WORDS:
            continue
        before = _number_before(tokens, index - 1, text)
        if before is not None and not _follows_digit(text, tokens[before[1]].start):
            value, first = before
            amounts[index] = Amount(
                value * PAISE_PER_RUPEE, (tokens[first].start, token.end), text[tokens[first].start : token.end]
            )
            continue
        after = _number_after(tokens, index + 1, text)  # "rupees nine thousand nine hundred"
        if after is not None:
            value, last = after
            amounts[index] = Amount(
                value * PAISE_PER_RUPEE, (token.start, tokens[last].end), text[token.start : tokens[last].end]
            )
    standalone = []
    for index, token in enumerate(tokens):
        if token.word != _PAISE_WORD:
            continue
        run = _number_before(tokens, index - 1, text)
        if run is None or run[0] >= PAISE_PER_RUPEE:
            continue
        value, first = run
        rupee_index = first - 2
        if first >= 2 and tokens[first - 1].word == _AND and rupee_index in amounts:
            base = amounts[rupee_index]
            end = token.end
            amounts[rupee_index] = Amount(
                base.paise + value, (base.span[0], end), text[base.span[0] : end]
            )
        else:
            standalone.append(
                Amount(value, (tokens[first].start, token.end), text[tokens[first].start : token.end])
            )
    return list(amounts.values()) + standalone


def _number_before(tokens: list[_Token], last: int, text: str) -> tuple[int, int] | None:
    """Value and first token index of the longest valid number ending at tokens[last]."""
    if last < 0 or tokens[last].word not in _NUMBER_WORDS:
        return None
    first = last
    while first - 1 >= 0 and _extends_run(tokens, first - 1, first, text):
        first -= 1
    for start in range(first, last + 1):
        words = [t.word for t in tokens[start : last + 1]]
        if words[0] == _AND:
            continue
        value = _words_to_number([w for w in words if w != _AND])
        if value is not None:
            return value, _include_article(tokens, start, text)
    return None


def _number_after(tokens: list[_Token], first: int, text: str) -> tuple[int, int] | None:
    """Value and last token index of the longest valid number starting at tokens[first]."""
    if first >= len(tokens) or tokens[first].word not in _NUMBER_WORDS:
        return None
    last = first
    while _run_continues(tokens, last, text):
        last += 1
        if tokens[last].word == _AND:
            last += 1
    for end in range(last, first - 1, -1):
        words = [t.word for t in tokens[first : end + 1] if t.word != _AND]
        value = _words_to_number(words)
        if value is not None:
            return value, end
    return None


def _follows_digit(text: str, position: int) -> bool:
    """'1.5 lakh': the scale word belongs to the digits before it, which the digit grammar reads."""
    return re.search(r"\d[\s.,]*$", text[:position]) is not None


def _include_article(tokens: list[_Token], start: int, text: str) -> int:
    """'a thousand rupees': the leading 'a' belongs to the amount (it means one)."""
    if tokens[start].word not in _SCALE_WORDS or start == 0 or tokens[start - 1].word != _A_WORD:
        return start
    return start - 1 if _JOINER_GAP.fullmatch(text[tokens[start - 1].end : tokens[start].start]) else start


def _run_continues(tokens: list[_Token], index: int, text: str) -> bool:
    """True if tokens[index + 1] (past an 'and') carries the number on."""
    following = index + 1
    if following >= len(tokens) or not _JOINER_GAP.fullmatch(text[tokens[index].end : tokens[following].start]):
        return False
    word = tokens[following].word
    if word in _NUMBER_WORDS:
        return True
    return (
        word == _AND
        and following + 1 < len(tokens)
        and tokens[following + 1].word in _NUMBER_WORDS
        and bool(_JOINER_GAP.fullmatch(text[tokens[following].end : tokens[following + 1].start]))
    )


def _extends_run(tokens: list[_Token], previous: int, current: int, text: str) -> bool:
    adjacent = _JOINER_GAP.fullmatch(text[tokens[previous].end : tokens[current].start])
    if not adjacent:
        return False
    word = tokens[previous].word
    if word in _NUMBER_WORDS:
        return True
    # "and" only joins when a number word sits on both sides ("one hundred and fifty").
    return word == _AND and previous - 1 >= 0 and tokens[previous - 1].word in _NUMBER_WORDS


def _words_to_number(words: list[str]) -> int | None:
    """Indian-English number words to an int, or None when the sequence is not a real number."""
    if words == [_ZERO]:
        return 0
    if words and words[0] in _SCALE_WORDS:
        words = [_ONE, *words]  # "a thousand" / "thousand rupees"
    total, group, last_multiplier = 0, [], None
    for word in words:
        if word in _MULTIPLIERS:
            multiplier = _MULTIPLIERS[word]
            value = _group_value(group, allow_large_hundreds=False)
            if not value or (last_multiplier is not None and multiplier >= last_multiplier):
                return None
            total += value * multiplier
            last_multiplier, group = multiplier, []
        else:
            group.append(word)
    tail = _group_value(group, allow_large_hundreds=last_multiplier is None)
    if tail is None or (tail == 0 and last_multiplier is None):
        return None
    return total + tail


def _group_value(words: list[str], *, allow_large_hundreds: bool) -> int | None:
    """Value of e.g. ['two', 'hundred', 'fifty', 'five'], below 1000, or ['twelve', 'hundred'] = 1200 on its own."""
    if _HUNDRED in words:
        at = words.index(_HUNDRED)
        multiple = _below_hundred(words[:at]) if at else None
        if not multiple or not (multiple <= 9 or allow_large_hundreds):
            return None
        hundreds, rest = multiple * 100, words[at + 1 :]
    else:
        hundreds, rest = 0, words
    below = _below_hundred(rest)
    return None if below is None else hundreds + below


def _below_hundred(words: list[str]) -> int | None:
    if not words:
        return 0
    if len(words) == 1:
        return _ONES.get(words[0], _TENS.get(words[0]))
    if len(words) == 2 and words[0] in _TENS and 1 <= _ONES.get(words[1], 0) <= 9:
        return _TENS[words[0]] + _ONES[words[1]]
    return None


# --- misquote rewriting -----------------------------------------------------------------------


def _rewrite(raw: str, paise: int) -> str:
    """The same amount text as `raw`, in the same form, showing `paise` instead."""
    if not re.search(r"\d", raw):
        return amount_words(paise)
    if re.search(r"\d\s*paise\b", raw, re.IGNORECASE):
        return f"{paise} paise"
    if _SCALED.search(raw):
        # "₹2 lakh" has no digit-for-digit rewrite; show the plain figure instead.
        return fmt_inr(paise) if "₹" in raw else f"{fmt_inr(paise)[1:]} rupees"
    return _NUMBER_PART.sub(lambda m: _format_like(m.group(0), paise), raw, count=1)


def _format_like(original: str, paise: int) -> str:
    """Format `paise` with the digit style of `original`: grouped commas and decimals if it had them."""
    shown = fmt_inr(paise)[1:]
    if "," not in original:
        shown = shown.replace(",", "")
    if "." in original and "." not in shown:
        shown += ".00"
    return shown
