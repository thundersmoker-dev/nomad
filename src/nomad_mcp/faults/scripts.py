"""The five trips every fault is replayed against (SPEC section 12).

A trip is data: which options make the journey, which of them a fault should poke, and the numbers
a correct service must produce. Option ids carry their dates, so trips are built from the anchor
Friday F and never go stale.

`base` is booked in ONE all-or-nothing hold, in this order: outbound flight(s), stay, activity,
return flight(s). Faults that fail "the second leg" rely on that order.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from nomad_mcp.constants import OptionKind

ID_SEPARATOR = ":"


class TripName:
    GOA = "goa_finale"
    JAIPUR = "jaipur_weekend"
    DELHI = "delhi_connection"
    KOCHI = "kochi_family"
    DUBAI = "dubai"


@dataclass(frozen=True)
class Swap:
    """Replace the booked `old` with `new` (a change that may have knock-on effects)."""

    old: str
    new: str
    follow_ups: int  # knock-on proposals the swap must report; see the notes beside each trip


@dataclass(frozen=True)
class Trip:
    name: str
    title: str
    budget_rupees: int
    base: tuple[str, ...]
    swap: Swap
    airline_cancels: str  # the booking the airline cancels; always a flight in `base`
    airline_cancel_follow_ups: int
    breaking_option: str  # bookable, but outside the trip: reported as a knock-on, never silent
    luxury_option: str  # valid for the trip, but more than anyone has left once `base` is booked
    unresolvable_option: str | None = None  # refused outright: breaks a rule with no resolution

    @property
    def first_flight(self) -> str:
        return self.base[0]


def _flight(code: str, day: date) -> str:
    return ID_SEPARATOR.join((OptionKind.FLIGHT, code, day.isoformat()))


def _stay(hotel: str, check_in: date, check_out: date) -> str:
    return ID_SEPARATOR.join((OptionKind.STAY, hotel, check_in.isoformat(), check_out.isoformat()))


def _activity(name: str, day: date) -> str:
    return ID_SEPARATOR.join((OptionKind.ACTIVITY, name, day.isoformat()))


def build_trips(friday: date) -> tuple[Trip, ...]:
    """The five trips anchored on `friday`, the F of SPEC section 0."""
    if not isinstance(friday, date) or friday.weekday() != 4:
        raise ValueError(f"trips are anchored on a Friday, got {friday!r}")

    def at(offset: int) -> date:
        return friday + timedelta(days=offset)

    return (
        # Goa: the finale's flight, Casa Calangute and kayaking, plus the flight home.
        # Cancelling the outbound flight strands three hotel nights and the kayaking: two knock-ons.
        Trip(
            name=TripName.GOA,
            title="Goa: Bangalore to Goa, Friday to Monday (the finale trip)",
            budget_rupees=50_000,
            base=(
                _flight("6E512", at(0)),
                _stay("casa-calangute", at(0), at(3)),
                _activity("kayaking", at(2)),
                _flight("6E6341", at(3)),
            ),
            swap=Swap(_flight("6E512", at(0)), _flight("6E512", at(1)), follow_ups=1),
            airline_cancels=_flight("6E512", at(0)),
            airline_cancel_follow_ups=2,
            breaking_option=_activity("scuba", at(4)),
            luxury_option=_stay("taj-fort-aguada", at(0), at(3)),
        ),
        # Jaipur: moving the outbound to Saturday morning strands Friday's night and the tour.
        Trip(
            name=TripName.JAIPUR,
            title="Jaipur weekend from Delhi",
            budget_rupees=40_000,
            base=(
                _flight("6E2041", at(0)),
                _stay("haveli-gulab", at(0), at(2)),
                _activity("amer-fort-tour", at(1)),
                _flight("6E2042", at(2)),
            ),
            swap=Swap(_flight("6E2041", at(0)), _flight("AI471", at(1)), follow_ups=2),
            airline_cancels=_flight("6E2041", at(0)),
            airline_cancel_follow_ups=2,
            breaking_option=_activity("balloon-ride", at(3)),
            luxury_option=_stay("amer-fort-palace", at(0), at(2)),
        ),
        # Delhi day trip with a connection: BLR to HYD to DEL, 60 minutes minimum, and home again.
        # A flight with a 35 minute layover must be refused; there is no way to fix it by cancelling.
        Trip(
            name=TripName.DELHI,
            title="Delhi day trip, Bangalore to Hyderabad to Delhi and back",
            budget_rupees=25_000,
            base=(
                _flight("6E7101", at(0)),
                _flight("6E7202", at(0)),
                _flight("6E6103", at(0)),
            ),
            swap=Swap(_flight("6E6103", at(0)), _flight("AI808", at(0)), follow_ups=0),
            airline_cancels=_flight("6E7101", at(0)),
            airline_cancel_follow_ups=0,
            breaking_option=_activity("old-delhi-food-walk", at(0)),
            luxury_option=_stay("aerocity-grand", at(0), at(1)),
            unresolvable_option=_flight("AI9333", at(0)),
        ),
        # Kochi: swapping to the afternoon flight is harmless, the airline cancelling is not.
        Trip(
            name=TripName.KOCHI,
            title="Kochi family trip",
            budget_rupees=40_000,
            base=(
                _flight("6E6403", at(0)),
                _stay("fort-kochi-heritage", at(0), at(3)),
                _activity("backwater-cruise", at(1)),
                _flight("6E6404", at(3)),
            ),
            swap=Swap(_flight("6E6403", at(0)), _flight("AI503", at(0)), follow_ups=0),
            airline_cancels=_flight("6E6403", at(0)),
            airline_cancel_follow_ups=2,
            breaking_option=_activity("kathakali-show", at(4)),
            luxury_option=_stay("cherai-beach-resort", at(0), at(3)),
        ),
        # Dubai: Asia/Dubai times, international fares and fees. The simulated catalogue has no
        # connecting international itinerary, so the 90 minute rule is covered by test_itinerary.
        Trip(
            name=TripName.DUBAI,
            title="Dubai, Bangalore to Dubai and back",
            budget_rupees=120_000,
            base=(
                _flight("EK567", at(0)),
                _stay("deira-creek-hotel", at(0), at(4)),
                _activity("desert-safari", at(0)),
                _flight("EK568", at(4)),
            ),
            swap=Swap(_flight("EK567", at(0)), _flight("EK569", at(0)), follow_ups=0),
            airline_cancels=_flight("EK567", at(0)),
            airline_cancel_follow_ups=2,
            breaking_option=_activity("burj-observation", at(5)),
            luxury_option=_stay("marina-bay-suites", at(0), at(4)),
        ),
    )
