"""Real Indian fares from Google Flights through SerpApi. Searches are live; booking is simulated.

Google Flights only shows fares: it cannot hold, book or cancel. So a "booking" here reprices the
flight against a fresh search and records a local reference, and cancellations use assumed fees
(labelled on every option), because Google Flights publishes no fare rules.

Each through fare is one bookable option, with its connections recorded separately. The free plan allows about 250 searches a month, so each route and day is fetched once
per CACHE_SECONDS and every reprice inside that window reuses it.
"""

from __future__ import annotations

import hashlib
import logging
import time
import uuid
from collections.abc import Callable
from datetime import date, datetime, timedelta
from functools import lru_cache
from typing import Any
from unicodedata import normalize
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import airportsdata
import httpx

from nomad_mcp.constants import OptionKind
from nomad_mcp.itinerary import DOMESTIC_MIN_CONNECTION, INTERNATIONAL_MIN_CONNECTION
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
from nomad_mcp.suppliers.places import Airport, Places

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
ALL_STOPS = "0"
QUERY_DEFAULTS = {"engine": "google_flights", "type": ONE_WAY, "stops": ALL_STOPS, "currency": "INR", "gl": "in", "hl": "en"}
AIRPORT_LOOKUP_PARAMS = {"engine": "google_flights_autocomplete", "gl": "in", "hl": "en"}


@lru_cache(maxsize=1)
def _world_airports() -> dict:
    return airportsdata.load("IATA")


def _place_key(text: str) -> str:
    return "".join(character for character in normalize("NFKD", text.casefold()) if character.isalnum())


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
        self._cached_airport_lookup = lru_cache(maxsize=512)(self._discover_airport)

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
        day = as_date(date, "date")
        options = self._route(self._airport_code(origin), self._airport_code(destination), day)
        wanted = [option for option in options if matches_time_of_day(option.start, time_of_day)]
        return sorted(wanted, key=lambda option: (option.start, option.price_paise, option.id))

    def _airport_code(self, text: str) -> str:
        if not isinstance(text, str) or not text.strip():
            raise UnknownPlace("Please give a city name or airport code.")
        name = " ".join(text.split())
        try:
            return self._places.airport(name).code
        except UnknownPlace:
            code = name.upper()
            if len(code) == 3 and code in _world_airports():
                return self._airport_details(code)[0].code
        code, error = self._cached_airport_lookup(name.casefold())
        if code is None:
            raise UnknownPlace(error)
        return code

    def _discover_airport(self, name: str) -> tuple[str | None, str]:
        response, body = self._request({**AIRPORT_LOOKUP_PARAMS, "q": name})
        if response.status_code >= httpx.codes.BAD_REQUEST or body is None:
            raise SupplierError(f"SerpApi airport lookup failed (HTTP {response.status_code}).")
        suggestions = body.get("suggestions", [])
        if body.get("error") and "suggestions" not in body:
            raise SupplierError("SerpApi could not complete the airport lookup.")
        if not isinstance(suggestions, list):
            raise SupplierError("SerpApi returned an invalid airport lookup response.")
        exact: dict[str, str] = {}
        query_key = _place_key(name)
        for match in suggestions:
            if not isinstance(match, dict) or not isinstance(match.get("airports"), list):
                continue
            city_name = match.get("name") or ""
            names = {_place_key(str(city_name)), _place_key(f"{city_name} {match.get('description') or ''}")}
            for airport in match.get("airports", []):
                if not isinstance(airport, dict):
                    continue
                code = airport.get("id")
                if not isinstance(code, str):
                    continue
                try:
                    _, city = self._airport_details(code)
                except UnknownPlace:
                    continue
                label = f"{airport.get('name') or city} ({code})"
                airport_names = {_place_key(str(airport.get(key) or "")) for key in ("name", "city")}
                if query_key in names or query_key in airport_names or query_key == _place_key(city):
                    exact[code] = label
        if len(exact) == 1:
            return next(iter(exact)), ""
        if exact:
            options = ", ".join(list(exact.values())[:6])
            return None, f"Which airport did you mean for {name!r}? Use one of these airport codes: {options}."
        return None, f"I couldn't find an airport for {name!r}. Try a nearby city or a three-letter airport code."

    def _airport_details(self, code: str) -> tuple[Airport, str]:
        try:
            airport = self._places.airport_by_code(code)
            return airport, self._places.city(code).name
        except UnknownPlace:
            record = _world_airports().get(code)
        if record is None:
            raise UnknownPlace(f"Unknown airport code {code!r}.")
        try:
            zone = ZoneInfo(record["tz"])
        except (KeyError, ValueError, ZoneInfoNotFoundError) as error:
            raise UnknownPlace(f"I don't have a reliable time zone for airport {code!r}.") from error
        city = record["city"] or record["name"]
        return Airport(code, city.casefold(), zone, record["country"]), city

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
                  "outbound_date": day.isoformat()}
        response, body = self._request(params)
        message = (body or {}).get("error")
        if message and message.startswith(NO_RESULTS_PREFIX):
            return []
        if response.status_code >= httpx.codes.BAD_REQUEST or message or body is None:
            # Never echo the URL: it carries the API key.
            raise SupplierError(f"SerpApi returned HTTP {response.status_code} ({message or 'no error detail'})")
        return body.get("best_flights", []) + body.get("other_flights", [])

    def _request(self, params: dict[str, Any]) -> tuple[httpx.Response, dict[str, Any] | None]:
        try:
            response = self._client.get(SERPAPI_URL, params={**params, "api_key": self._api_key})
        except httpx.HTTPError as error:
            raise SupplierError(f"SerpApi unreachable: {type(error).__name__}") from error
        return response, _json_or_none(response)

    def _offer_to_option_or_none(self, offer: dict[str, Any]) -> Option | None:
        try:
            return self._offer_to_option(offer)
        except (SupplierError, UnknownPlace, KeyError, ValueError) as error:
            logger.warning("skipping SerpApi offer: %s: %s", type(error).__name__, error)
            return None

    def _offer_to_option(self, offer: dict[str, Any]) -> Option:
        legs = offer["flights"]
        if not legs:
            raise SupplierError("empty flight offer")
        if offer.get("price") is None:
            raise SupplierError("offer has no price (Google Flights shows it as unavailable)")
        leg = legs[0]
        origin, origin_city = self._airport_details(leg["departure_airport"]["id"])
        destination, destination_city = self._airport_details(legs[-1]["arrival_airport"]["id"])
        start = _local(leg["departure_airport"]["time"], origin.zone)
        end = _local(legs[-1]["arrival_airport"]["time"], destination.zone)
        stops = []
        identity = []
        previous = None
        for segment in legs:
            dep, _ = self._airport_details(segment["departure_airport"]["id"])
            arr, _ = self._airport_details(segment["arrival_airport"]["id"])
            leave = _local(segment["departure_airport"]["time"], dep.zone)
            land = _local(segment["arrival_airport"]["time"], arr.zone)
            if land.timestamp() <= leave.timestamp():
                raise ValueError("invalid flight times")
            identity.append((dep.code, arr.code, leave.isoformat(), land.isoformat(), segment["flight_number"]))
            if previous:
                airport, arrival, international = previous
                minutes = int((leave.timestamp() - arrival.timestamp()) // 60)
                minimum = INTERNATIONAL_MIN_CONNECTION if international or dep.country != arr.country or airport.country != dep.country else DOMESTIC_MIN_CONNECTION
                if timedelta(minutes=minutes) < minimum:
                    raise ValueError("invalid connection times")
                stops.append({"airport": airport.code, "departure_airport": dep.code, "minutes": minutes,
                              "arrival": arrival.isoformat(), "departure": leave.isoformat(),
                              "overnight": leave.astimezone(airport.zone).date() > arrival.date()})
            previous = arr, land, dep.country != arr.country
        connection = ", ".join(
            f"{s['minutes'] // 60}h {s['minutes'] % 60}m in {s['airport']}"
            + (f" (transfer to {s['departure_airport']})" if s["airport"] != s["departure_airport"] else "")
            + (" overnight" if s["overnight"] else "") for s in stops
        )
        price = rupees(int(offer["price"]))
        flight_no = leg["flight_number"]
        return Option(
            id=_option_id(origin.code, destination.code, start, flight_no) + (
                "-" + hashlib.sha256(repr(identity).encode()).hexdigest()[:20] if stops else ""
            ),
            kind=OptionKind.FLIGHT,
            supplier=self.label,
            title=f"{leg['airline']} {flight_no} {origin.code} to {destination.code}" + (f" via {connection}" if stops else ""),
            city=destination_city,
            start=start,
            end=end,
            price_paise=price,
            attrs={
                Attr.AIRLINE: leg["airline"],
                Attr.AIRLINE_LOGO: leg.get("airline_logo") or offer.get("airline_logo"),
                Attr.AIRCRAFT: leg.get("airplane"),
                Attr.TRAVEL_CLASS: leg.get("travel_class"),
                Attr.FLIGHT_NO: flight_no,
                Attr.ORIGIN: origin.code,
                Attr.DESTINATION: destination.code,
                Attr.ORIGIN_CITY: origin_city,
                Attr.DESTINATION_CITY: destination_city,
                Attr.DURATION_MIN: int((end.timestamp() - start.timestamp()) // 60),
                "layovers": stops, "connection_summary": connection or "Nonstop",
                "destination_country": destination.country,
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
