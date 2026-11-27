"""Flights from Duffel's test-mode API (v2). Never used with a live token.

Only direct (one slice, one segment) offers are kept: the itinerary models every leg as its own
flight, so a connection is two bookings the traveller chose, not one offer. Duffel prices are
converted to INR with a fixed, labelled rate table; they are not live FX rates.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from nomad_mcp.constants import DUFFEL_TEST_TOKEN_PREFIX, OptionKind
from nomad_mcp.money import PAISE_PER_RUPEE
from nomad_mcp.suppliers.base import (
    DUFFEL_LABEL,
    Attr,
    BookResult,
    CancelResult,
    Option,
    OptionNotFound,
    PolicyKey,
    SupplierBooking,
    SupplierError,
    TimeOfDay,
    as_date,
    is_red_eye,
    matches_time_of_day,
    require_time_of_day,
)
from nomad_mcp.suppliers.places import Places

logger = logging.getLogger(__name__)

DUFFEL_BASE_URL = "https://api.duffel.com"
DUFFEL_VERSION = "v2"
REQUEST_TIMEOUT_SECONDS = 30.0
SUPPLIER_TIMEOUT_MS = 10_000
OPTION_ID_PREFIX = f"{OptionKind.FLIGHT}:duffel:"

# Fixed on purpose so every quote is reproducible; labelled as such in option attrs.
FIXED_INR_RATES: dict[str, Decimal] = {
    "INR": Decimal("1"),
    "USD": Decimal("83"),
    "EUR": Decimal("90"),
    "GBP": Decimal("105"),
    "AED": Decimal("22.6"),
    "SGD": Decimal("62"),
    "AUD": Decimal("55"),
}
RATE_NOTE = "fixed INR rates, not live"

# Test-mode placeholder traveller: Duffel needs passenger details, our agent never collects them.
TEST_PASSENGER = {
    "title": "mr",
    "given_name": "Nomad",
    "family_name": "Traveller",
    "gender": "m",
    "born_on": "1990-01-01",
    "email": "traveller@example.com",
    "phone_number": "+919999999999",
}


class DuffelAttr:
    """Extra Option.attrs keys that only Duffel options carry."""

    OFFER_ID = "duffel_offer_id"
    CURRENCY = "duffel_currency"
    TOTAL_AMOUNT = "duffel_total_amount"
    PASSENGER_IDS = "duffel_passenger_ids"
    RATE_NOTE = "rate_note"


def to_paise(amount: str, currency: str) -> int:
    """Convert a Duffel decimal string to INR paise using the fixed rate table."""
    if currency not in FIXED_INR_RATES:
        raise SupplierError(f"no fixed INR rate for currency {currency!r}")
    paise = Decimal(amount) * FIXED_INR_RATES[currency] * PAISE_PER_RUPEE
    return int(paise.quantize(Decimal(1), rounding=ROUND_HALF_UP))


class DuffelSupplier:
    label = DUFFEL_LABEL

    def __init__(
        self,
        token: str,
        client: httpx.Client | None = None,
        base_url: str = DUFFEL_BASE_URL,
        places: Places | None = None,
    ) -> None:
        if not isinstance(token, str) or not token.startswith(DUFFEL_TEST_TOKEN_PREFIX):
            raise ValueError(f"Duffel token must be a test-mode token starting {DUFFEL_TEST_TOKEN_PREFIX!r}")
        self._client = client or httpx.Client(timeout=REQUEST_TIMEOUT_SECONDS)
        self._base_url = base_url.rstrip("/")
        self._places = places or Places()
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Duffel-Version": DUFFEL_VERSION,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    # -- Supplier protocol -------------------------------------------------

    def search(self, kind: str, **query: Any) -> list[Option]:
        if kind != OptionKind.FLIGHT:
            raise ValueError(f"Duffel only sells flights, not {kind!r}")
        return self._search_flights(**query)

    def get(self, option_id: str) -> Option:
        return self._offer_to_option(self._request("GET", f"/air/offers/{_offer_id(option_id)}"))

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
        passenger_ids = fresh.attrs[DuffelAttr.PASSENGER_IDS]
        order = self._request(
            "POST",
            "/air/orders",
            body={
                "type": "instant",
                "selected_offers": [fresh.attrs[DuffelAttr.OFFER_ID]],
                "payments": [
                    {
                        "type": "balance",
                        "currency": fresh.attrs[DuffelAttr.CURRENCY],
                        "amount": fresh.attrs[DuffelAttr.TOTAL_AMOUNT],
                    }
                ],
                "passengers": [{"id": passenger_id, **TEST_PASSENGER} for passenger_id in passenger_ids],
                "metadata": {"nomad_session_id": session_id},
            },
        )
        return {"supplier_ref": order["id"], "pnr": order.get("booking_reference")}

    def cancel(
        self, booking: SupplierBooking, nights: list[str] | None = None, *, as_change: bool = False
    ) -> CancelResult:
        # Why as_change is ignored: Duffel quotes one refund per order; the books record what it says.
        if not isinstance(booking, SupplierBooking):
            raise TypeError(f"booking must be a SupplierBooking, got {booking!r}")
        if nights is not None:
            raise ValueError("flights have no nights to cancel")
        quote = self._request("POST", "/air/order_cancellations", body={"order_id": booking.supplier_ref})
        if quote.get("refund_amount") is None:
            raise SupplierError(f"Duffel gave no refund quote for order {booking.supplier_ref}")
        confirmed = self._request("POST", f"/air/order_cancellations/{quote['id']}/actions/confirm")
        if confirmed.get("confirmed_at") is None:
            raise SupplierError(f"Duffel did not confirm the cancellation of {booking.supplier_ref}")
        paid = booking.option.price_paise
        refund = min(paid, to_paise(confirmed["refund_amount"], confirmed["refund_currency"]))
        return {"fee_paise": paid - refund, "refund_paise": refund}

    # -- search ------------------------------------------------------------

    def _search_flights(
        self, origin: str, destination: str, date: date, time_of_day: str = TimeOfDay.ANY, **_: Any
    ) -> list[Option]:
        require_time_of_day(time_of_day)  # before any network call
        body = {
            "slices": [
                {
                    "origin": self._places.airport(origin).code,
                    "destination": self._places.airport(destination).code,
                    "departure_date": as_date(date, "date").isoformat(),
                }
            ],
            "passengers": [{"type": "adult"}],
            "cabin_class": "economy",
            "max_connections": 0,
        }
        params = {"return_offers": "true", "supplier_timeout": str(SUPPLIER_TIMEOUT_MS)}
        request = self._request("POST", "/air/offer_requests", body=body, params=params)
        options = [
            option
            for offer in request.get("offers", [])
            if (option := self._offer_to_option_or_none(offer)) is not None
        ]
        wanted = [option for option in options if matches_time_of_day(option.start, time_of_day)]
        return sorted(wanted, key=lambda option: (option.start, option.price_paise, option.id))

    def _offer_to_option_or_none(self, offer: dict[str, Any]) -> Option | None:
        try:
            return self._offer_to_option(offer)
        except SupplierError as error:
            logger.warning("skipping Duffel offer %s: %s", offer.get("id"), error)
            return None

    def _offer_to_option(self, offer: dict[str, Any]) -> Option:
        slices = offer["slices"]
        if len(slices) != 1 or len(slices[0]["segments"]) != 1:
            raise SupplierError(f"offer {offer['id']} is not a direct one-way flight")
        segment = slices[0]["segments"][0]
        origin, destination = segment["origin"], segment["destination"]
        start = _local(segment["departing_at"], origin)
        end = _local(segment["arriving_at"], destination)
        price = to_paise(offer["total_amount"], offer["total_currency"])
        carrier = segment["marketing_carrier"]
        conditions = offer.get("conditions") or {}
        return Option(
            id=OPTION_ID_PREFIX + offer["id"],
            kind=OptionKind.FLIGHT,
            supplier=self.label,
            title=f"{carrier['name']} {carrier['iata_code']} {segment['marketing_carrier_flight_number']} "
            f"{origin['iata_code']} to {destination['iata_code']}",
            city=destination["city_name"],
            start=start,
            end=end,
            price_paise=price,
            attrs={
                Attr.AIRLINE: carrier["name"],
                Attr.FLIGHT_NO: f"{carrier['iata_code']} {segment['marketing_carrier_flight_number']}",
                Attr.ORIGIN: origin["iata_code"],
                Attr.DESTINATION: destination["iata_code"],
                Attr.ORIGIN_CITY: origin["city_name"],
                Attr.DESTINATION_CITY: destination["city_name"],
                Attr.DURATION_MIN: int((end - start) / timedelta(minutes=1)),
                Attr.RED_EYE: is_red_eye(start),
                Attr.INTERNATIONAL: origin["iata_country_code"] != destination["iata_country_code"],
                DuffelAttr.OFFER_ID: offer["id"],
                DuffelAttr.CURRENCY: offer["total_currency"],
                DuffelAttr.TOTAL_AMOUNT: offer["total_amount"],
                DuffelAttr.PASSENGER_IDS: [passenger["id"] for passenger in offer["passengers"]],
                DuffelAttr.RATE_NOTE: RATE_NOTE,
            },
            policy={
                PolicyKey.CHANGE_FEE: _fee_paise(conditions.get("change_before_departure"), price),
                PolicyKey.CANCEL_FEE: _fee_paise(conditions.get("refund_before_departure"), price),
            },
        )

    # -- HTTP --------------------------------------------------------------

    def _request(
        self, method: str, path: str, body: dict[str, Any] | None = None, params: dict[str, str] | None = None
    ) -> dict[str, Any]:
        try:
            response = self._client.request(
                method,
                self._base_url + path,
                headers=self._headers,
                params=params,
                json={"data": body} if body is not None else None,
            )
        except httpx.HTTPError as error:
            raise SupplierError(f"Duffel unreachable: {type(error).__name__}") from error
        if response.status_code >= httpx.codes.BAD_REQUEST:
            raise _error_for(response)
        return response.json()["data"]


def _offer_id(option_id: str) -> str:
    if not isinstance(option_id, str) or not option_id.startswith(OPTION_ID_PREFIX):
        raise OptionNotFound(f"not a Duffel option id: {option_id!r}")
    return option_id[len(OPTION_ID_PREFIX) :]


def _local(text: str, airport: dict[str, Any]) -> datetime:
    """Duffel sends local wall-clock times without an offset; the airport's zone completes them."""
    return datetime.fromisoformat(text).replace(tzinfo=ZoneInfo(airport["time_zone"]))


def _fee_paise(condition: dict[str, Any] | None, fare_paise: int) -> int:
    """Unknown or disallowed means the whole fare is at risk: fail closed."""
    if not condition or not condition.get("allowed"):
        return fare_paise
    if condition.get("penalty_amount") is None:
        return 0
    return min(fare_paise, to_paise(condition["penalty_amount"], condition["penalty_currency"]))


def _error_for(response: httpx.Response) -> SupplierError:
    try:
        error = response.json()["errors"][0]
        detail = f"{error.get('code')}: {error.get('message')}"
    except (ValueError, KeyError, IndexError):
        detail = "no error detail"
    message = f"Duffel returned HTTP {response.status_code} ({detail})"
    if response.status_code == httpx.codes.NOT_FOUND:
        return OptionNotFound(message)
    return SupplierError(message)
