"""Itinerary rules (SPEC section 7): pure functions over a session's active bookings.

booking.py adapts its stored bookings into `ItineraryBooking` and calls `check_itinerary`.
Nothing here touches the database, the clock or a supplier.

Input contract
- `start` / `end` must be timezone-aware and already in the location's local zone (a flight
  departs in the origin's zone and arrives in the destination's). `timezone` (IANA name) is
  optional; when set, spoken times are converted to it.
- flights:    attrs `origin`, `destination` (airport codes), optional `international` (bool)
- stays:      attrs `nights` (ISO dates of the nights still booked); policy
              `per_night_cancel_fee_paise` (charged once per cancel_nights action), falling back
              to `cancel_fee_paise`
- activities: policy `cancel_fee_paise`
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from nomad_mcp.constants import Action, OptionKind
from nomad_mcp.money import amount_words
from nomad_mcp.speech import say_date, say_time


class Rule:
    STAY_NIGHTS_MATCH_FLIGHTS = "stay_nights_match_flights"
    MIN_CONNECTION = "min_connection"
    ACTIVITY_INSIDE_STAY = "activity_inside_stay"
    TIMEZONES = "timezones"


class Attr:
    ORIGIN = "origin"
    DESTINATION = "destination"
    INTERNATIONAL = "international"
    NIGHTS = "nights"


class PolicyKey:
    CANCEL_FEE = "cancel_fee_paise"
    PER_NIGHT_CANCEL_FEE = "per_night_cancel_fee_paise"


DOMESTIC_MIN_CONNECTION = timedelta(minutes=60)
INTERNATIONAL_MIN_CONNECTION = timedelta(minutes=90)
# Why: two flights further apart than this are separate trips, not a connection.
CONNECTION_WINDOW = timedelta(hours=24)
ACTIVITY_BUFFER_AFTER_ARRIVAL = timedelta(hours=2)
_WORDS_NEEDING_AN = frozenset({"eight", "eighteen", "eighty", "eleven"})


@dataclass(frozen=True, eq=False)
class ItineraryBooking:
    booking_id: str
    kind: str
    title: str
    start: datetime
    end: datetime
    city: str = ""
    timezone: str = ""
    attrs: Mapping[str, Any] = field(default_factory=dict)
    policy: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.booking_id, str) or not self.booking_id:
            raise ValueError("booking_id must be a non-empty string")
        if self.kind not in OptionKind.ALL:
            raise ValueError(f"unknown booking kind {self.kind!r}")
        if not isinstance(self.start, datetime) or not isinstance(self.end, datetime):
            raise TypeError("start and end must be datetimes")


@dataclass(frozen=True)
class Resolution:
    action: str
    booking_id: str
    nights: tuple[str, ...] | None = None

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"action": self.action, "booking_id": self.booking_id}
        if self.nights is not None:
            result["nights"] = list(self.nights)
        return result


@dataclass(frozen=True)
class Violation:
    rule: str
    message: str
    say: str
    booking_ids: tuple[str, ...]
    resolution: Resolution | None = None

    @property
    def key(self) -> tuple:
        """Identity used to tell a new violation from one that already existed."""
        nights = self.resolution.nights if self.resolution else None
        return (self.rule, tuple(sorted(self.booking_ids)), nights)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule": self.rule,
            "message": self.message,
            "say": self.say,
            "booking_ids": list(self.booking_ids),
            "resolution": self.resolution.to_dict() if self.resolution else None,
        }


@dataclass(frozen=True)
class _FlightChain:
    """Flights joined by connections: one journey with a departure and an arrival."""

    legs: tuple[ItineraryBooking, ...]

    @property
    def departure(self) -> datetime:
        return self.legs[0].start

    @property
    def arrival(self) -> datetime:
        return self.legs[-1].end


def check_itinerary(
    bookings: Sequence[ItineraryBooking],
    *,
    removed_ids: Collection[str] = (),
    added: Sequence[ItineraryBooking] = (),
) -> list[Violation]:
    """All rule violations of `bookings`, after optionally removing and adding bookings.

    The removed/added arguments let a proposed change be judged before it is applied.
    """
    if bookings is None or added is None or removed_ids is None:
        raise ValueError("bookings, removed_ids and added must not be None")
    kept = [booking for booking in bookings if booking.booking_id not in set(removed_ids)]
    combined = kept + list(added)
    _require_unique_ids(combined)

    violations = _timezone_violations(combined)
    naive_ids = {booking_id for violation in violations for booking_id in violation.booking_ids}
    aware = [booking for booking in combined if booking.booking_id not in naive_ids]

    chains = _flight_chains([b for b in aware if b.kind == OptionKind.FLIGHT])
    for booking in aware:
        if booking.kind == OptionKind.STAY:
            violations.extend(_stay_violations(booking, chains))
        elif booking.kind == OptionKind.ACTIVITY:
            violations.extend(_activity_violations(booking, chains))
    violations.extend(_connection_violations(chains))
    return violations


def new_violations(before: Iterable[Violation], after: Iterable[Violation]) -> list[Violation]:
    """Violations in `after` that were not already present in `before`."""
    known = {violation.key for violation in before}
    return [violation for violation in after if violation.key not in known]


def _require_unique_ids(bookings: Sequence[ItineraryBooking]) -> None:
    ids = [booking.booking_id for booking in bookings]
    if len(ids) != len(set(ids)):
        raise ValueError(f"duplicate booking ids in itinerary: {sorted(ids)}")


def _timezone_violations(bookings: Sequence[ItineraryBooking]) -> list[Violation]:
    violations = []
    for booking in bookings:
        if _is_aware(booking.start) and _is_aware(booking.end):
            continue
        message = f"{booking.title} has a time without a timezone, so it cannot be checked."
        violations.append(
            Violation(Rule.TIMEZONES, message, message, (booking.booking_id,), resolution=None)
        )
    return violations


def _is_aware(value: datetime) -> bool:
    return value.tzinfo is not None and value.utcoffset() is not None


def _flight_chains(flights: Sequence[ItineraryBooking]) -> list[_FlightChain]:
    chains: list[list[ItineraryBooking]] = []
    for leg in sorted(flights, key=lambda flight: flight.start):
        if chains and _is_connection(chains[-1][-1], leg):
            chains[-1].append(leg)
        else:
            chains.append([leg])
    return [_FlightChain(tuple(legs)) for legs in chains]


def _is_connection(previous: ItineraryBooking, following: ItineraryBooking) -> bool:
    arrives_at = previous.attrs.get(Attr.DESTINATION)
    departs_from = following.attrs.get(Attr.ORIGIN)
    if not arrives_at or arrives_at != departs_from:
        return False
    return following.start - previous.end < CONNECTION_WINDOW


def _connection_violations(chains: Sequence[_FlightChain]) -> list[Violation]:
    violations = []
    for chain in chains:
        for previous, following in zip(chain.legs, chain.legs[1:]):
            international = bool(
                previous.attrs.get(Attr.INTERNATIONAL) or following.attrs.get(Attr.INTERNATIONAL)
            )
            minimum = INTERNATIONAL_MIN_CONNECTION if international else DOMESTIC_MIN_CONNECTION
            layover = following.start - previous.end
            if layover >= minimum:
                continue
            airport = previous.attrs.get(Attr.DESTINATION)
            minutes = int(layover.total_seconds() // 60)
            required = int(minimum.total_seconds() // 60)
            message = (
                f"Connection at {airport} is {minutes} minutes; "
                f"{'international' if international else 'domestic'} needs {required}."
            )
            say = (
                f"Your connection at {airport} is only {minutes} minutes, "
                f"and you need at least {required}."
            )
            violations.append(
                Violation(
                    Rule.MIN_CONNECTION,
                    message,
                    say,
                    (previous.booking_id, following.booking_id),
                )
            )
    return violations


def _stay_violations(stay: ItineraryBooking, chains: Sequence[_FlightChain]) -> list[Violation]:
    if not chains:
        return []
    nights = sorted(_parse_nights(stay))
    outbound = chains[0]
    arrival_date = outbound.arrival.date()
    violations = []

    too_early = [night for night in nights if night < arrival_date]
    if too_early:
        flight_day = _weekday(outbound.departure.date())
        # With every night before the flight, nobody necessarily moved it (the airline may have
        # cancelled the outbound), so "moving the flight" would misdescribe what happened.
        if len(too_early) == len(nights):
            opening = f"Your flight now arrives on {flight_day}, which leaves {_nights_phrase(too_early)} unused."
        else:
            opening = f"Moving the flight to {flight_day} leaves {_nights_phrase(too_early)} unused."
        violations.append(_unused_nights(stay, too_early, opening))

    if len(chains) > 1:
        return_date = chains[-1].departure.date()
        too_late = [night for night in nights if night >= return_date]
        if too_late:
            opening = (
                f"Your flight home leaves on {_weekday(return_date)}, "
                f"which leaves {_nights_phrase(too_late)} unused."
            )
            violations.append(_unused_nights(stay, too_late, opening))
    return violations


def _unused_nights(stay: ItineraryBooking, nights: list[date], opening: str) -> Violation:
    fee = _stay_night_cancel_fee(stay)
    pronoun = "it" if len(nights) == 1 else "them"
    say = f"{opening} Cancel {pronoun} {_fee_phrase(fee)}, or keep {pronoun}?"
    message = f"{stay.title}: nights {', '.join(n.isoformat() for n in nights)} fall outside the flights."
    resolution = Resolution(
        Action.CANCEL_NIGHTS, stay.booking_id, tuple(night.isoformat() for night in nights)
    )
    return Violation(Rule.STAY_NIGHTS_MATCH_FLIGHTS, message, say, (stay.booking_id,), resolution)


def _activity_violations(
    activity: ItineraryBooking, chains: Sequence[_FlightChain]
) -> list[Violation]:
    if not chains:
        return []
    earliest = chains[0].arrival + ACTIVITY_BUFFER_AFTER_ARRIVAL
    latest = chains[-1].departure if len(chains) > 1 else None
    if activity.start >= earliest and (latest is None or activity.start < latest):
        return []
    local = _local(activity.start, activity.timezone)
    when = f"{say_date(local)} at {say_time(local)}"
    message = f"{activity.title} on {when} is outside the trip."
    fee = int(activity.policy.get(PolicyKey.CANCEL_FEE, 0))
    say = f"{activity.title} on {when} falls outside your trip. Cancel it {_fee_phrase(fee)}, or keep it?"
    resolution = Resolution(Action.CANCEL, activity.booking_id)
    return [Violation(Rule.ACTIVITY_INSIDE_STAY, message, say, (activity.booking_id,), resolution)]


def _stay_night_cancel_fee(stay: ItineraryBooking) -> int:
    policy = stay.policy
    return int(policy.get(PolicyKey.PER_NIGHT_CANCEL_FEE, policy.get(PolicyKey.CANCEL_FEE, 0)))


def _fee_phrase(fee_paise: int) -> str:
    if fee_paise <= 0:
        return "at no charge"
    words = amount_words(fee_paise)
    adjective = words[: -len("s")] if words.endswith(" rupees") else words
    first_word = adjective.replace("-", " ").split()[0]
    article = "an" if first_word in _WORDS_NEEDING_AN else "a"
    return f"for {article} {adjective} fee"


def _nights_phrase(nights: Sequence[date]) -> str:
    days = [f"{_weekday(night)}'s" for night in nights]
    if len(days) == 1:
        return f"{days[0]} hotel night"
    return f"{', '.join(days[:-1])} and {days[-1]} hotel nights"


def _weekday(value: date) -> str:
    return say_date(value).split(",")[0]


def _parse_nights(stay: ItineraryBooking) -> list[date]:
    # fromisoformat raises on garbage: a stay with unreadable nights must fail loudly.
    return [date.fromisoformat(night) for night in stay.attrs.get(Attr.NIGHTS, [])]


def _local(value: datetime, timezone: str) -> datetime:
    return value.astimezone(ZoneInfo(timezone)) if timezone else value
