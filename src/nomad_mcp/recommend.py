"""Recommendation scoring (SPEC section 8): deterministic, in parts, never touching money state.

booking.py adapts supplier Options into `Candidate`, the profile into `RecommendProfile`, and
passes the session's spendable paise. Ranking puts options the traveller can afford first
(ordered by score), then the over-budget ones, which stay visible with a shortfall.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from nomad_mcp.constants import OptionKind
from nomad_mcp.money import fmt_inr

POINTS_TIME_MATCH = 50
POINTS_RED_EYE = -40
POINTS_LOYALTY = 10
POINTS_BEACH_FACING = 20
RED_EYE_FROM_HOUR = 22
RED_EYE_UNTIL_HOUR = 5
ANY_TIME = "any"

_TIME_OF_DAY_HOURS = {
    "morning": range(5, 12),
    "afternoon": range(12, 17),
    "evening": range(17, 21),
    "night": (*range(21, 24), *range(0, 5)),
}


class Attr:
    AIRLINE = "airline"
    BEACH_FACING = "beach_facing"


@dataclass(frozen=True, eq=False)
class Candidate:
    option_id: str
    kind: str
    title: str
    price_paise: int
    start: datetime  # aware, in the location's local zone
    attrs: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.option_id, str) or not self.option_id:
            raise ValueError("option_id must be a non-empty string")
        if self.kind not in OptionKind.ALL:
            raise ValueError(f"unknown option kind {self.kind!r}")
        if isinstance(self.price_paise, bool) or not isinstance(self.price_paise, int) or self.price_paise < 0:
            raise ValueError(f"price_paise must be a non-negative int, got {self.price_paise!r}")
        if self.start.tzinfo is None:
            raise ValueError("start must be timezone-aware")


@dataclass(frozen=True)
class RecommendProfile:
    no_red_eye: bool = False
    loyalty: Mapping[str, str] = field(default_factory=dict)  # airline -> number


@dataclass(frozen=True)
class Wants:
    time_of_day: str = ANY_TIME
    beach_facing: bool = False


@dataclass(frozen=True)
class ScorePart:
    points: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {"points": self.points, "reason": self.reason}


@dataclass(frozen=True)
class RankedOption:
    option_id: str
    title: str
    price_paise: int
    score: int
    parts: tuple[ScorePart, ...]
    shortfall_paise: int  # 0 when affordable
    label: str  # "" when affordable, else "₹X over what's left"

    def to_dict(self) -> dict[str, Any]:
        return {
            "option_id": self.option_id,
            "title": self.title,
            "price_paise": self.price_paise,
            "score": self.score,
            "parts": [part.to_dict() for part in self.parts],
            "shortfall_paise": self.shortfall_paise,
            "label": self.label,
        }


def parse_wants(text: str | None) -> Wants:
    """Read the free-text `wants` argument of the recommend tool."""
    if text is None:
        return Wants()
    lowered = text.lower()
    time_of_day = next((name for name in _TIME_OF_DAY_HOURS if name in lowered), ANY_TIME)
    return Wants(time_of_day=time_of_day, beach_facing="beach" in lowered)


def is_red_eye(start: datetime) -> bool:
    return start.hour >= RED_EYE_FROM_HOUR or start.hour < RED_EYE_UNTIL_HOUR


def recommend(
    candidates: Sequence[Candidate],
    *,
    spendable_paise: int,
    wants: Wants = Wants(),
    profile: RecommendProfile = RecommendProfile(),
) -> list[RankedOption]:
    if candidates is None or wants is None or profile is None:
        raise ValueError("candidates, wants and profile must not be None")
    if isinstance(spendable_paise, bool) or not isinstance(spendable_paise, int) or spendable_paise < 0:
        raise ValueError(f"spendable_paise must be a non-negative int, got {spendable_paise!r}")
    ids = [candidate.option_id for candidate in candidates]
    if len(ids) != len(set(ids)):
        raise ValueError(f"duplicate option ids: {sorted(ids)}")
    if wants.time_of_day != ANY_TIME and wants.time_of_day not in _TIME_OF_DAY_HOURS:
        raise ValueError(f"unknown time_of_day {wants.time_of_day!r}")

    scored = [
        (candidate, _score_parts(candidate, wants, profile)) for candidate in candidates
    ]
    ordered = sorted(
        scored,
        key=lambda pair: (
            pair[0].price_paise > spendable_paise,
            -sum(part.points for part in pair[1]),
            pair[0].price_paise,
            pair[0].option_id,
        ),
    )
    return [
        _ranked(candidate, parts, rank, ordered, spendable_paise)
        for rank, (candidate, parts) in enumerate(ordered)
    ]


def _score_parts(candidate: Candidate, wants: Wants, profile: RecommendProfile) -> list[ScorePart]:
    parts = []
    is_flight = candidate.kind == OptionKind.FLIGHT
    if is_flight or candidate.kind == OptionKind.ACTIVITY:
        if wants.time_of_day != ANY_TIME and candidate.start.hour in _TIME_OF_DAY_HOURS[wants.time_of_day]:
            parts.append(ScorePart(POINTS_TIME_MATCH, f"matches the {wants.time_of_day} you asked for"))
    if is_flight and profile.no_red_eye and is_red_eye(candidate.start):
        parts.append(ScorePart(POINTS_RED_EYE, "red-eye, and you prefer to avoid those"))
    if is_flight and _loyalty_matches(candidate, profile):
        parts.append(ScorePart(POINTS_LOYALTY, f"you have a {candidate.attrs[Attr.AIRLINE]} loyalty number"))
    if wants.beach_facing and candidate.attrs.get(Attr.BEACH_FACING):
        parts.append(ScorePart(POINTS_BEACH_FACING, "beach-facing, as you asked"))
    return parts


def _loyalty_matches(candidate: Candidate, profile: RecommendProfile) -> bool:
    airline = str(candidate.attrs.get(Attr.AIRLINE, "")).strip().lower()
    return bool(airline) and airline in {name.strip().lower() for name in profile.loyalty}


def _ranked(
    candidate: Candidate,
    parts: list[ScorePart],
    rank: int,
    ordered: Sequence[tuple[Candidate, list[ScorePart]]],
    spendable_paise: int,
) -> RankedOption:
    price_part = _price_part(candidate, rank, ordered)
    all_parts = (*parts, *([price_part] if price_part else []))
    shortfall = max(0, candidate.price_paise - spendable_paise)
    return RankedOption(
        option_id=candidate.option_id,
        title=candidate.title,
        price_paise=candidate.price_paise,
        score=sum(part.points for part in all_parts),
        parts=tuple(all_parts),
        shortfall_paise=shortfall,
        label=f"{fmt_inr(shortfall)} over what's left" if shortfall else "",
    )


def _price_part(
    candidate: Candidate, rank: int, ordered: Sequence[tuple[Candidate, list[ScorePart]]]
) -> ScorePart | None:
    """Compare against the runner-up (for the winner) or the winner (for everyone else)."""
    if len(ordered) < 2:
        return None
    other, other_name = (ordered[1][0], "the runner-up") if rank == 0 else (ordered[0][0], "the top pick")
    difference = candidate.price_paise - other.price_paise
    if difference == 0:
        return ScorePart(0, f"same price as {other_name}")
    direction = "more" if difference > 0 else "less"
    return ScorePart(0, f"{fmt_inr(abs(difference))} {direction} than {other_name}")
