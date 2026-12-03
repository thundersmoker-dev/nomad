"""What every supplier must look like: the Option a traveller can buy and the Supplier protocol.

Money is integer paise. Datetimes are always timezone-aware and carry the zone of the place
they happen in, so speech.say_time speaks the local wall clock.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Protocol, TypedDict
from zoneinfo import ZoneInfo

from nomad_mcp.constants import OptionKind
from nomad_mcp.money import require_paise

SIMULATED_LABEL = "simulated (recorded fares)"
DUFFEL_LABEL = "duffel (test mode)"
SERPAPI_LABEL = "google flights via serpapi (live fares, simulated booking)"

FRIDAY = 4  # datetime.weekday()


class PolicyKey:
    """Keys of Option.policy, all in paise."""

    CHANGE_FEE = "change_fee_paise"
    CANCEL_FEE = "cancel_fee_paise"
    PER_NIGHT_CANCEL_FEE = "per_night_cancel_fee_paise"


class Attr:
    """Keys of Option.attrs shared with the itinerary, recommend and booking modules."""

    # flights
    AIRLINE = "airline"
    AIRLINE_LOGO = "airline_logo"
    AIRCRAFT = "aircraft"
    TRAVEL_CLASS = "travel_class"
    FLIGHT_NO = "flight_no"
    ORIGIN = "origin"  # IATA code
    DESTINATION = "destination"  # IATA code
    ORIGIN_CITY = "origin_city"
    DESTINATION_CITY = "destination_city"
    DURATION_MIN = "duration_min"
    RED_EYE = "red_eye"
    INTERNATIONAL = "international"
    # stays
    NIGHTS = "nights"  # ISO dates of every night slept
    PER_NIGHT = "per_night_paise"
    BEACH_FACING = "beach_facing"
    AREA = "area"
    # activities
    TAGS = "tags"


class TimeOfDay:
    ANY = "any"
    MORNING = "morning"
    AFTERNOON = "afternoon"
    EVENING = "evening"
    NIGHT = "night"

    ALL = (ANY, MORNING, AFTERNOON, EVENING, NIGHT)


# Same buckets speech.say_time uses, so what is searched is what is spoken.
_MORNING_FROM, _AFTERNOON_FROM, _EVENING_FROM, _NIGHT_FROM = 5, 12, 17, 21
_RED_EYE_FROM_HOUR = 22
_RED_EYE_BEFORE_HOUR = 5


class SupplierError(Exception):
    """The supplier refused or failed. BookingService maps this to SUPPLIER_ERROR."""


class OptionNotFound(SupplierError, LookupError):
    """No such option or booking. BookingService maps this to NOT_FOUND."""


class UnknownPlace(ValueError):
    """The city or airport is not one this supplier knows. BookingService maps this to BAD_INPUT."""


class BookResult(TypedDict):
    supplier_ref: str
    pnr: str | None


class CancelResult(TypedDict):
    fee_paise: int
    refund_paise: int


@dataclass(frozen=True)
class Option:
    id: str
    kind: str
    supplier: str
    title: str
    city: str
    start: datetime
    end: datetime
    price_paise: int
    attrs: dict[str, Any] = field(default_factory=dict)
    policy: dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.id or not isinstance(self.id, str):
            raise ValueError("option id must be a non-empty string")
        if self.kind not in OptionKind.ALL:
            raise ValueError(f"unknown option kind {self.kind!r}")
        for name, moment in (("start", self.start), ("end", self.end)):
            if not isinstance(moment, datetime) or moment.tzinfo is None:
                raise ValueError(f"option {self.id}: {name} must be a timezone-aware datetime")
        if self.end < self.start:
            raise ValueError(f"option {self.id}: ends before it starts")
        require_paise(self.price_paise, f"option {self.id} price_paise")
        for key, fee in self.policy.items():
            require_paise(fee, f"option {self.id} policy {key}", allow_zero=True)

    @property
    def nights(self) -> tuple[str, ...]:
        return tuple(self.attrs.get(Attr.NIGHTS, ()))

    def fee(self, key: str) -> int:
        """A fee from the policy; a missing fee is an error, not a free cancellation."""
        if key not in self.policy:
            raise ValueError(f"option {self.id} has no {key} in its policy")
        return self.policy[key]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "supplier": self.supplier,
            "title": self.title,
            "city": self.city,
            "start": self.start.isoformat(),
            "start_tz": _zone_name(self.start),
            "end": self.end.isoformat(),
            "end_tz": _zone_name(self.end),
            "price_paise": self.price_paise,
            "attrs": dict(self.attrs),
            "policy": dict(self.policy),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Option:
        return cls(
            id=data["id"],
            kind=data["kind"],
            supplier=data["supplier"],
            title=data["title"],
            city=data["city"],
            start=_parse_aware(data["start"], data.get("start_tz")),
            end=_parse_aware(data["end"], data.get("end_tz")),
            price_paise=data["price_paise"],
            attrs=dict(data.get("attrs", {})),
            policy=dict(data.get("policy", {})),
        )


@dataclass(frozen=True)
class SupplierBooking:
    """What a supplier needs to cancel something it booked."""

    option: Option
    supplier_ref: str
    pnr: str | None = None


class Supplier(Protocol):
    label: str

    def search(self, kind: str, **query: Any) -> list[Option]:
        """flight: origin, destination, date, time_of_day. stay: city, check_in, check_out,
        beach_facing. activity: city, date_from, date_to, query. Dates are `date` objects."""

    def get(self, option_id: str) -> Option: ...

    def reprice(self, option_id: str) -> int: ...

    def book(self, option: Option, session_id: str) -> BookResult: ...

    def cancel(
        self, booking: SupplierBooking, nights: list[str] | None = None, *, as_change: bool = False
    ) -> CancelResult:
        """Cancel a booking (or some nights of a stay). `as_change` says the cancellation is the old
        half of a swap, which suppliers price with their change fee instead of their cancel fee."""
        ...


def next_friday(today: date) -> date:
    """The first Friday strictly after `today`: the anchor F of every simulated trip."""
    days_ahead = (FRIDAY - today.weekday()) % 7 or 7
    return today + timedelta(days=days_ahead)


def time_of_day_of(moment: datetime) -> str:
    hour = moment.hour
    if _MORNING_FROM <= hour < _AFTERNOON_FROM:
        return TimeOfDay.MORNING
    if _AFTERNOON_FROM <= hour < _EVENING_FROM:
        return TimeOfDay.AFTERNOON
    if _EVENING_FROM <= hour < _NIGHT_FROM:
        return TimeOfDay.EVENING
    return TimeOfDay.NIGHT


def require_time_of_day(wanted: str) -> str:
    if wanted not in TimeOfDay.ALL:
        raise ValueError(f"time_of_day must be one of {TimeOfDay.ALL}, got {wanted!r}")
    return wanted


def matches_time_of_day(moment: datetime, wanted: str) -> bool:
    return require_time_of_day(wanted) == TimeOfDay.ANY or time_of_day_of(moment) == wanted


def is_red_eye(departure: datetime) -> bool:
    return departure.hour >= _RED_EYE_FROM_HOUR or departure.hour < _RED_EYE_BEFORE_HOUR


def as_date(value: object, name: str) -> date:
    """Accept a date or an ISO string; anything else is a caller bug."""
    if isinstance(value, datetime):
        raise TypeError(f"{name} must be a date, not a datetime")
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError as error:
            raise ValueError(f"{name} must be YYYY-MM-DD, got {value!r}") from error
    raise TypeError(f"{name} must be a date or ISO string, got {value!r}")


def _zone_name(moment: datetime) -> str | None:
    zone = moment.tzinfo
    return zone.key if isinstance(zone, ZoneInfo) else None


def _parse_aware(text: str, zone_name: str | None) -> datetime:
    moment = datetime.fromisoformat(text)
    return moment.astimezone(ZoneInfo(zone_name)) if zone_name else moment
