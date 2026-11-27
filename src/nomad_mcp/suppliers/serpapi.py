"""Real Indian fares from Google Flights through SerpApi. Searches are live; booking is simulated.

Google Flights only shows fares: it cannot hold, book or cancel. So a "booking" here reprices the
flight against a fresh search and records a local reference, and cancellations use assumed fees
(labelled on every option), because Google Flights publishes no fare rules.

Only nonstop flights are kept, for the same reason as Duffel: the itinerary models every leg as its
own flight. The free plan allows about 250 searches a month, so each route and day is fetched once
per CACHE_SECONDS and every reprice inside that window reuses it.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any

import httpx

from nomad_mcp.constants import OptionKind
from nomad_mcp.money import rupees
from nomad_mcp.suppliers.base import (
    SERPAPI_LABEL,
    Attr,
    BookResult,
    CancelResult,
    Option,
    OptionNotFound,
    PolicyKey,
    SupplierBooking,
    SupplierError,
    TimeOfDay,
    UnknownPlace,
    as_date,
    is_red_eye,
    matches_time_of_day,
    require_time_of_day,
)
from nomad_mcp.suppliers.places import Places

logger = logging.getLogger(__name__)

SERPAPI_URL = "https://serpapi.com/search.json"
REQUEST_TIMEOUT_SECONDS = 60.0
# Long enough to cover a hold (HOLD_MINUTES defaults to 10) so confirming does not cost a search.
CACHE_SECONDS = 15 * 60
ID_PREFIX = f"{OptionKind.FLIGHT}:serpapi:"
ID_SEPARATOR = ":"
LOCAL_TIME_FORMAT = "%Y-%m-%d %H:%M"
ASSUMED_CHANGE_FEE = rupees(700)
ASSUMED_CANCEL_FEE = rupees(1500)
FEE_NOTE = "live Google Flights fare; booking simulated, fees assumed"
BOOKING_REF_PREFIX = "serpapi-sim-"
# SerpApi answers "no flights" with an error message and HTTP 200; it is an empty result, not a failure.
NO_RESULTS_PREFIX = "Google Flights hasn't returned any results"

ONE_WAY = "2"
NONSTOP_ONLY = "1"
QUERY_DEFAULTS = {"engine": "google_flights", "type": ONE_WAY, "stops": NONSTOP_ONLY, "currency": "INR", "gl": "in", "hl": "en"}


class SerpApiAttr:
    """Extra Option.attrs keys that only SerpApi options carry."""

    FEE_NOTE = "fee_note"


class SerpApiSupplier:
    label = SERPAPI_LABEL

    def __init__(
        self,
        api_key: str,
        client: httpx.Client | None = None,
        places: Places | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not isinstance(api_key, str) or not api_key.strip():
            raise ValueError("a SerpApi key is required")
        self._api_key = api_key
        self._client = client or httpx.Client(timeout=REQUEST_TIMEOUT_SECONDS)
        self._places = places or Places()
        self._clock = clock
        self._searches: dict[tuple[str, str, date], tuple[float, list[Option]]] = {}

    # -- Supplier protocol -------------------------------------------------

    def search(self, kind: str, **query: Any) -> list[Option]:
        if kind != OptionKind.FLIGHT:
            raise ValueError(f"SerpApi only finds flights, not {kind!r}")
        return self._search_flights(**query)

    def get(self, option_id: str) -> Option:
        origin, destination, day = _route_of(option_id)
        for option in self._route(origin, destination, day):
            if option.id == option_id:
                return option
        raise OptionNotFound(f"{option_id} is no longer offered")

    def reprice(self, option_id: str) -> int:
        return self.get(option_id).price_paise

    def book(self, option: Option, session_id: str) -> BookResult:
        if not isinstance(option, Option):
            raise TypeError(f"option must be an Option, got {option!r}")
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("session_id must be a non-empty string")
        fresh = self.get(option.id)
        if fresh.price_paise != option.price_paise:
            raise SupplierError(f"{option.id} now costs {fresh.price_paise} paise, not {option.price_paise}")
        return {"supplier_ref": BOOKING_REF_PREFIX + uuid.uuid4().hex[:12], "pnr": None}

    def cancel(
        self, booking: SupplierBooking, nights: list[str] | None = None, *, as_change: bool = False
    ) -> CancelResult:
        if not isinstance(booking, SupplierBooking):
            raise TypeError(f"booking must be a SupplierBooking, got {booking!r}")
        if nights is not None:
            raise ValueError("flights have no nights to cancel")
        paid = booking.option.price_paise
        fee = booking.option.fee(PolicyKey.CHANGE_FEE if as_change else PolicyKey.CANCEL_FEE)
        return {"fee_paise": fee, "refund_paise": paid - fee}

    # -- search ------------------------------------------------------------

    def _search_flights(
        self, origin: str, destination: str, date: date, time_of_day: str = TimeOfDay.ANY, **_: Any
    ) -> list[Option]:
        require_time_of_day(time_of_day)  # before spending a search
        options = self._route(self._places.airport(origin).code, self._places.airport(destination).code, as_date(date, "date"))
        wanted = [option for option in options if matches_time_of_day(option.start, time_of_day)]
        return sorted(wanted, key=lambda option: (option.start, option.price_paise, option.id))

    def _route(self, origin: str, destination: str, day: date) -> list[Option]:
        key = (origin, destination, day)
        cached = self._searches.get(key)
        if cached is not None and self._clock() - cached[0] < CACHE_SECONDS:
            return cached[1]
        offers = self._fetch(origin, destination, day)
        options = [option for offer in offers if (option := self._offer_to_option_or_none(offer)) is not None]
        self._searches[key] = (self._clock(), options)
        return options

    def _fetch(self, origin: str, destination: str, day: date) -> list[dict[str, Any]]:
        params = {**QUERY_DEFAULTS, "departure_id": origin, "arrival_id": destination,
                  "outbound_date": day.isoformat(), "api_key": self._api_key}
        try:
            response = self._client.get(SERPAPI_URL, params=params)
        except httpx.HTTPError as error:
            raise SupplierError(f"SerpApi unreachable: {type(error).__name__}") from error
        body = _json_or_none(response)
        message = (body or {}).get("error")
        if message and message.startswith(NO_RESULTS_PREFIX):
            return []
        if response.status_code >= httpx.codes.BAD_REQUEST or message or body is None:
            # Never echo the URL: it carries the API key.
            raise SupplierError(f"SerpApi returned HTTP {response.status_code} ({message or 'no error detail'})")
        return body.get("best_flights", []) + body.get("other_flights", [])

    def _offer_to_option_or_none(self, offer: dict[str, Any]) -> Option | None:
        try:
            return self._offer_to_option(offer)
        except (SupplierError, UnknownPlace, KeyError, ValueError) as error:
            logger.warning("skipping SerpApi offer: %s: %s", type(error).__name__, error)
            return None

    def _offer_to_option(self, offer: dict[str, Any]) -> Option:
        legs = offer["flights"]
        if len(legs) != 1:
            raise SupplierError(f"offer has {len(legs)} legs, not a nonstop flight")
        if offer.get("price") is None:
            raise SupplierError("offer has no price (Google Flights shows it as unavailable)")
        leg = legs[0]
        origin = self._places.airport_by_code(leg["departure_airport"]["id"])
        destination = self._places.airport_by_code(leg["arrival_airport"]["id"])
        start = _local(leg["departure_airport"]["time"], origin.zone)
        end = _local(leg["arrival_airport"]["time"], destination.zone)
        price = rupees(int(offer["price"]))
        flight_no = leg["flight_number"]
        origin_city = self._places.city(origin.code).name
        destination_city = self._places.city(destination.code).name
        return Option(
            id=_option_id(origin.code, destination.code, start, flight_no),
            kind=OptionKind.FLIGHT,
            supplier=self.label,
            title=f"{leg['airline']} {flight_no} {origin.code} to {destination.code}",
            city=destination_city,
            start=start,
            end=end,
            price_paise=price,
            attrs={
                Attr.AIRLINE: leg["airline"],
                Attr.FLIGHT_NO: flight_no,
                Attr.ORIGIN: origin.code,
                Attr.DESTINATION: destination.code,
                Attr.ORIGIN_CITY: origin_city,
                Attr.DESTINATION_CITY: destination_city,
                Attr.DURATION_MIN: int((end - start) / timedelta(minutes=1)),
                Attr.RED_EYE: is_red_eye(start),
                Attr.INTERNATIONAL: origin.country != destination.country,
                SerpApiAttr.FEE_NOTE: FEE_NOTE,
            },
            policy={
                PolicyKey.CHANGE_FEE: min(ASSUMED_CHANGE_FEE, price),
                PolicyKey.CANCEL_FEE: min(ASSUMED_CANCEL_FEE, price),
            },
        )


def _option_id(origin: str, destination: str, start: datetime, flight_no: str) -> str:
    """Route and day are in the id so get() can find the flight again after a restart."""
    parts = (origin, destination, start.date().isoformat(), start.strftime("%H%M"), flight_no.replace(" ", ""))
    return ID_PREFIX + ID_SEPARATOR.join(parts)


def _route_of(option_id: str) -> tuple[str, str, date]:
    if not isinstance(option_id, str) or not option_id.startswith(ID_PREFIX):
        raise OptionNotFound(f"not a SerpApi option id: {option_id!r}")
    parts = option_id[len(ID_PREFIX) :].split(ID_SEPARATOR)
    if len(parts) != 5:
        raise OptionNotFound(f"malformed SerpApi option id: {option_id!r}")
    try:
        return parts[0], parts[1], date.fromisoformat(parts[2])
    except ValueError as error:
        raise OptionNotFound(f"malformed SerpApi option id: {option_id!r}") from error


def _local(text: str, zone) -> datetime:
    """Google Flights gives the airport's wall-clock time with no offset; the airport's zone completes it."""
    return datetime.strptime(text, LOCAL_TIME_FORMAT).replace(tzinfo=zone)


def _json_or_none(response: httpx.Response) -> dict[str, Any] | None:
    try:
        body = response.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None
