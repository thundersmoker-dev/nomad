"""Recorded-fare supplier: a deterministic catalogue that never goes stale.

Flights are stored as day offsets from the anchor F (the first Friday after today, worked out at
every call so a server left running past its Friday still has the finale's flights), stays and
activities are available on any date. Everything is local time in the place's IANA zone.
Failure-injection hooks (fail_next_book, fail_next_cancel, set_price, airline_cancel) exist so fault
replays can break the supplier on purpose.
"""

from __future__ import annotations

import json
import secrets
import string
import threading
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from nomad_mcp.config import traveller_today
from nomad_mcp.constants import OptionKind, Status
from nomad_mcp.money import require_paise, rupees
from nomad_mcp.suppliers.base import (
    SIMULATED_LABEL,
    Attr,
    BookResult,
    CancelResult,
    Option,
    OptionNotFound,
    PolicyKey,
    SupplierBooking,
    SupplierError,
    as_date,
    is_red_eye,
    matches_time_of_day,
    next_friday,
    TimeOfDay,
)
from nomad_mcp.suppliers.places import DATA_DIR, Places

STAY_CHECK_IN = time(14, 0)
STAY_CHECK_OUT = time(11, 0)
MAX_STAY_NIGHTS = 30
MAX_ACTIVITY_RANGE_DAYS = 31
PNR_LENGTH = 6
REF_PREFIX = "SIM-"
ID_SEPARATOR = ":"


@dataclass
class _FailureTrigger:
    """Fails exactly one call, after letting `after` calls succeed."""

    name: str
    remaining: int | None = None

    def arm(self, after: int) -> None:
        if isinstance(after, bool) or not isinstance(after, int) or after < 0:
            raise ValueError(f"after must be a non-negative int, got {after!r}")
        self.remaining = after

    def check(self) -> None:
        if self.remaining is None:
            return
        if self.remaining > 0:
            self.remaining -= 1
            return
        self.remaining = None
        raise SupplierError(f"simulated supplier failure during {self.name}")


@dataclass
class _Booked:
    option: Option
    status: str = Status.BOOKED
    cancelled_nights: list[str] = field(default_factory=list)

    def remaining_paise(self) -> int:
        if self.option.kind != OptionKind.STAY:
            return self.option.price_paise
        left = len(self.option.nights) - len(self.cancelled_nights)
        return left * self.option.attrs[Attr.PER_NIGHT]


class SimulatedSupplier:
    label = SIMULATED_LABEL

    def __init__(
        self, anchor: date | None = None, data_dir: Path = DATA_DIR, today: Callable[[], date] = traveller_today
    ) -> None:
        """`anchor` pins F (tests, fault replays); without it F follows `today` on every call."""
        self._fixed_anchor = anchor
        self._today = today
        self._places = Places(data_dir)
        self._flights = self._index_flights(_load(data_dir, "flights.json"))
        self._stays = {entry["id"]: entry for entry in _load(data_dir, "stays.json")}
        self._activities = {entry["id"]: entry for entry in _load(data_dir, "activities.json")}
        self._price_overrides: dict[str, int] = {}
        self._booked: dict[str, _Booked] = {}
        self._refunds_owed: dict[str, int] = {}
        self._book_failure = _FailureTrigger("book")
        self._cancel_failure = _FailureTrigger("cancel")
        self._lock = threading.RLock()

    @property
    def anchor(self) -> date:
        return self._fixed_anchor if self._fixed_anchor is not None else next_friday(self._today())

    # -- Supplier protocol -------------------------------------------------

    def search(self, kind: str, **query: Any) -> list[Option]:
        searchers = {
            OptionKind.FLIGHT: self._search_flights,
            OptionKind.STAY: self._search_stays,
            OptionKind.ACTIVITY: self._search_activities,
        }
        if kind not in searchers:
            raise ValueError(f"unknown option kind {kind!r}")
        options = searchers[kind](**query)
        return sorted((self._priced(option) for option in options), key=lambda o: (o.start, o.price_paise, o.id))

    def get(self, option_id: str) -> Option:
        if not isinstance(option_id, str) or not option_id:
            raise ValueError("option_id must be a non-empty string")
        return self._priced(self._build(option_id))

    def reprice(self, option_id: str) -> int:
        return self.get(option_id).price_paise

    def book(self, option: Option, session_id: str) -> BookResult:
        if not isinstance(option, Option):
            raise TypeError(f"option must be an Option, got {option!r}")
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("session_id must be a non-empty string")
        with self._lock:
            self._book_failure.check()
            current = self.get(option.id)
            if current.price_paise != option.price_paise:
                raise SupplierError(
                    f"{option.id} now costs {current.price_paise} paise, not {option.price_paise}"
                )
            supplier_ref = REF_PREFIX + secrets.token_hex(4).upper()
            self._booked[supplier_ref] = _Booked(current)
            pnr = _random_pnr() if current.kind == OptionKind.FLIGHT else None
            return {"supplier_ref": supplier_ref, "pnr": pnr}

    def cancel(
        self, booking: SupplierBooking, nights: list[str] | None = None, *, as_change: bool = False
    ) -> CancelResult:
        if not isinstance(booking, SupplierBooking):
            raise TypeError(f"booking must be a SupplierBooking, got {booking!r}")
        with self._lock:
            state = self._live_booking(booking.supplier_ref)
            self._cancel_failure.check()
            if nights is None:
                outcome = self._cancel_all(state, PolicyKey.CHANGE_FEE if as_change else PolicyKey.CANCEL_FEE)
            else:
                outcome = self._cancel_nights(state, nights)
            self._owe_refund(booking.supplier_ref, outcome["refund_paise"])
            return outcome

    # -- failure injection -------------------------------------------------

    def fail_next_book(self, after: int = 0) -> None:
        """Make one book() call fail, after `after` successful ones (2nd leg: after=1)."""
        self._book_failure.arm(after)

    def fail_next_cancel(self, after: int = 0) -> None:
        self._cancel_failure.arm(after)

    def set_price(self, option_id: str, price_paise: int) -> None:
        """Change what search/get/reprice/book see for this option (a fare change)."""
        require_paise(price_paise, "price_paise")
        option = self._build(option_id)
        if option.kind == OptionKind.STAY and price_paise % len(option.nights):
            raise ValueError("a stay's price must be a whole number of paise per night")
        self._price_overrides[option_id] = price_paise

    def clear_prices(self) -> None:
        self._price_overrides.clear()

    def airline_cancel(self, booking: SupplierBooking) -> int:
        """The supplier cancels on its side. Returns the full refund, with no fee."""
        if not isinstance(booking, SupplierBooking):
            raise TypeError(f"booking must be a SupplierBooking, got {booking!r}")
        with self._lock:
            state = self._live_booking(booking.supplier_ref)
            refund = state.remaining_paise()
            state.status = Status.SUPPLIER_CANCELLED
            self._owe_refund(booking.supplier_ref, refund)
            return refund

    def pay_refund(self, supplier_ref: str) -> int:
        """The supplier pays back what it owes for this booking, once. Returns the paise (the refund webhook)."""
        with self._lock:
            return self._refunds_owed.pop(supplier_ref, 0)

    def live_bookings(self) -> list[SupplierBooking]:
        """Bookings still standing; fault replays use it to prove nothing was booked twice."""
        with self._lock:
            return [
                SupplierBooking(state.option, ref)
                for ref, state in self._booked.items()
                if state.status == Status.BOOKED
            ]

    def booking_count(self, option_id: str) -> int:
        return sum(1 for booking in self.live_bookings() if booking.option.id == option_id)

    # -- cancellation ------------------------------------------------------

    def _live_booking(self, supplier_ref: str) -> _Booked:
        state = self._booked.get(supplier_ref)
        if state is None:
            raise OptionNotFound(f"no booking {supplier_ref!r} at this supplier")
        if state.status != Status.BOOKED:
            raise SupplierError(f"booking {supplier_ref} is already {state.status}")
        return state

    def _owe_refund(self, supplier_ref: str, refund_paise: int) -> None:
        self._refunds_owed[supplier_ref] = self._refunds_owed.get(supplier_ref, 0) + refund_paise

    def _cancel_all(self, state: _Booked, fee_key: str) -> CancelResult:
        remaining = state.remaining_paise()
        fee = min(state.option.fee(fee_key), remaining)
        state.status = Status.CANCELLED
        return {"fee_paise": fee, "refund_paise": remaining - fee}

    def _cancel_nights(self, state: _Booked, nights: list[str]) -> CancelResult:
        option = state.option
        if option.kind != OptionKind.STAY:
            raise ValueError(f"only stays have nights to cancel, not {option.kind}")
        if not nights or len(set(nights)) != len(nights):
            raise ValueError("nights must be a non-empty list without repeats")
        still_booked = set(option.nights) - set(state.cancelled_nights)
        unknown = set(nights) - still_booked
        if unknown:
            raise ValueError(f"nights {sorted(unknown)} are not booked on {option.id}")
        amount = len(nights) * option.attrs[Attr.PER_NIGHT]
        fee = min(len(nights) * option.fee(PolicyKey.PER_NIGHT_CANCEL_FEE), amount)
        state.cancelled_nights.extend(nights)
        if set(state.cancelled_nights) == set(option.nights):
            state.status = Status.CANCELLED
        return {"fee_paise": fee, "refund_paise": amount - fee}

    # -- catalogue ---------------------------------------------------------

    def _index_flights(self, entries: list[dict[str, Any]]) -> dict[tuple[str, int], dict[str, Any]]:
        index: dict[tuple[str, int], dict[str, Any]] = {}
        for entry in entries:
            key = (entry["code"], entry["day_offset"])
            if key in index:
                raise ValueError(f"flights.json repeats {key}")
            self._places.airport_by_code(entry["origin"])
            self._places.airport_by_code(entry["destination"])
            index[key] = entry
        return index

    def _search_flights(
        self, origin: str, destination: str, date: date, time_of_day: str = TimeOfDay.ANY, **_: Any
    ) -> list[Option]:
        origin_code = self._places.airport(origin).code
        destination_code = self._places.airport(destination).code
        offset = (as_date(date, "date") - self.anchor).days
        options = [
            self._flight_option(entry)
            for (_code, entry_offset), entry in self._flights.items()
            if entry_offset == offset and entry["origin"] == origin_code and entry["destination"] == destination_code
        ]
        return [option for option in options if matches_time_of_day(option.start, time_of_day)]

    def _flight_option(self, entry: dict[str, Any]) -> Option:
        origin = self._places.airport_by_code(entry["origin"])
        destination = self._places.airport_by_code(entry["destination"])
        departure_date = self.anchor + timedelta(days=entry["day_offset"])
        start = datetime.combine(departure_date, time.fromisoformat(entry["depart"]), tzinfo=origin.zone)
        end = (start.astimezone(UTC) + timedelta(minutes=entry["duration_min"])).astimezone(destination.zone)
        return Option(
            id=ID_SEPARATOR.join((OptionKind.FLIGHT, entry["code"], departure_date.isoformat())),
            kind=OptionKind.FLIGHT,
            supplier=self.label,
            title=f"{entry['airline']} {entry['flight_no']} {origin.code} to {destination.code}",
            city=self._places.city(destination.code).name,
            start=start,
            end=end,
            price_paise=rupees(entry["price_inr"]),
            attrs={
                Attr.AIRLINE: entry["airline"],
                Attr.FLIGHT_NO: entry["flight_no"],
                Attr.ORIGIN: origin.code,
                Attr.DESTINATION: destination.code,
                Attr.ORIGIN_CITY: self._places.city(origin.code).name,
                Attr.DESTINATION_CITY: self._places.city(destination.code).name,
                Attr.DURATION_MIN: entry["duration_min"],
                Attr.RED_EYE: is_red_eye(start),
                Attr.INTERNATIONAL: origin.country != destination.country,
            },
            policy={
                PolicyKey.CHANGE_FEE: rupees(entry["change_fee_inr"]),
                PolicyKey.CANCEL_FEE: rupees(entry["cancel_fee_inr"]),
            },
        )

    def _search_stays(
        self, city: str, check_in: date, check_out: date, beach_facing: bool | None = None, **_: Any
    ) -> list[Option]:
        city_key = self._places.city(city).key
        check_in, check_out = as_date(check_in, "check_in"), as_date(check_out, "check_out")
        options = [
            self._stay_option(entry, check_in, check_out)
            for entry in self._stays.values()
            if entry["city"] == city_key
        ]
        if beach_facing is None:
            return options
        return [option for option in options if option.attrs[Attr.BEACH_FACING] == beach_facing]

    def _stay_option(self, entry: dict[str, Any], check_in: date, check_out: date) -> Option:
        night_count = (check_out - check_in).days
        if not 1 <= night_count <= MAX_STAY_NIGHTS:
            raise ValueError(f"a stay must be 1 to {MAX_STAY_NIGHTS} nights, got {night_count}")
        zone = self._places.city(entry["city"]).zone
        per_night = rupees(entry["per_night_inr"])
        return Option(
            id=ID_SEPARATOR.join((OptionKind.STAY, entry["id"], check_in.isoformat(), check_out.isoformat())),
            kind=OptionKind.STAY,
            supplier=self.label,
            title=entry["name"],
            city=self._places.city(entry["city"]).name,
            start=datetime.combine(check_in, STAY_CHECK_IN, tzinfo=zone),
            end=datetime.combine(check_out, STAY_CHECK_OUT, tzinfo=zone),
            price_paise=night_count * per_night,
            attrs={
                Attr.NIGHTS: [(check_in + timedelta(days=n)).isoformat() for n in range(night_count)],
                Attr.PER_NIGHT: per_night,
                Attr.BEACH_FACING: entry["beach_facing"],
                Attr.AREA: entry["area"],
            },
            policy={
                PolicyKey.CHANGE_FEE: rupees(entry["change_fee_inr"]),
                PolicyKey.CANCEL_FEE: rupees(entry["cancel_fee_inr"]),
                PolicyKey.PER_NIGHT_CANCEL_FEE: rupees(entry["per_night_cancel_fee_inr"]),
            },
        )

    def _search_activities(
        self, city: str, date_from: date, date_to: date, query: str | None = None, **_: Any
    ) -> list[Option]:
        city_key = self._places.city(city).key
        first, last = as_date(date_from, "date_from"), as_date(date_to, "date_to")
        span = (last - first).days
        if not 0 <= span < MAX_ACTIVITY_RANGE_DAYS:
            raise ValueError(f"activity dates must span 1 to {MAX_ACTIVITY_RANGE_DAYS} days")
        wanted = query.lower().strip() if query else None
        return [
            self._activity_option(entry, first + timedelta(days=day))
            for entry in self._activities.values()
            if entry["city"] == city_key and _activity_matches(entry, wanted)
            for day in range(span + 1)
        ]

    def _activity_option(self, entry: dict[str, Any], day: date) -> Option:
        zone = self._places.city(entry["city"]).zone
        start = datetime.combine(day, time.fromisoformat(entry["start"]), tzinfo=zone)
        fee = rupees(entry["cancel_fee_inr"])
        return Option(
            id=ID_SEPARATOR.join((OptionKind.ACTIVITY, entry["id"], day.isoformat())),
            kind=OptionKind.ACTIVITY,
            supplier=self.label,
            title=entry["name"],
            city=self._places.city(entry["city"]).name,
            start=start,
            end=start + timedelta(minutes=entry["duration_min"]),
            price_paise=rupees(entry["price_inr"]),
            attrs={Attr.DURATION_MIN: entry["duration_min"], Attr.TAGS: list(entry["tags"])},
            policy={PolicyKey.CHANGE_FEE: fee, PolicyKey.CANCEL_FEE: fee},
        )

    def _build(self, option_id: str) -> Option:
        """Rebuild an option from its id; ids carry the dates, so no search state is needed."""
        parts = option_id.split(ID_SEPARATOR)
        try:
            if parts[0] == OptionKind.FLIGHT and len(parts) == 3:
                return self._build_flight(parts[1], as_date(parts[2], "date"))
            if parts[0] == OptionKind.STAY and len(parts) == 4:
                entry = self._stays[parts[1]]
                return self._stay_option(entry, as_date(parts[2], "check_in"), as_date(parts[3], "check_out"))
            if parts[0] == OptionKind.ACTIVITY and len(parts) == 3:
                return self._activity_option(self._activities[parts[1]], as_date(parts[2], "date"))
        except (KeyError, ValueError) as error:
            raise OptionNotFound(f"no such option {option_id!r}") from error
        raise OptionNotFound(f"no such option {option_id!r}")

    def _build_flight(self, code: str, day: date) -> Option:
        return self._flight_option(self._flights[(code, (day - self.anchor).days)])

    def _priced(self, option: Option) -> Option:
        override = self._price_overrides.get(option.id)
        if override is None:
            return option
        if option.kind != OptionKind.STAY:
            return replace(option, price_paise=override)
        attrs = {**option.attrs, Attr.PER_NIGHT: override // len(option.nights)}
        return replace(option, price_paise=override, attrs=attrs)


def _activity_matches(entry: dict[str, Any], wanted: str | None) -> bool:
    if wanted is None:
        return True
    haystack = [entry["name"].lower(), *entry["tags"]]
    return any(wanted in text for text in haystack)


def _random_pnr() -> str:
    return "".join(secrets.choice(string.ascii_uppercase) for _ in range(PNR_LENGTH))


def _load(data_dir: Path, name: str) -> list[dict[str, Any]]:
    return json.loads((data_dir / name).read_text(encoding="utf-8"))
