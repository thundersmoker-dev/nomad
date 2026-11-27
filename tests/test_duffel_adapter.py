"""Duffel adapter against recorded v2 fixtures. The transport is a mock: no test touches the network."""

import json
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from nomad_mcp.constants import OptionKind
from nomad_mcp.money import rupees
from nomad_mcp.suppliers import CompositeSupplier, DuffelSupplier, SimulatedSupplier, SupplierBooking
from nomad_mcp.suppliers.base import Attr, OptionNotFound, PolicyKey, SupplierError, TimeOfDay
from nomad_mcp.suppliers.duffel import FIXED_INR_RATES, TEST_PASSENGER, DuffelAttr, to_paise

FIXTURES = Path(__file__).parent / "fixtures" / "duffel"
TOKEN = "duffel_test_unit"
OFFER_ID = "off_00009htYpSCXrwaB9Dn001"
OPTION_ID = f"flight:duffel:{OFFER_ID}"
ORDER_ID = "ord_00009hthhsUZ8W4LxQgkjo"
CANCELLATION_ID = "ore_00009qzZWzjDipIkqpaUAj"


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text())


class FakeDuffel:
    """Routes (method, path) to a canned response and records every request."""

    def __init__(self, routes: dict[tuple[str, str], tuple[int, str]]) -> None:
        self.routes = routes
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status, name = self.routes[(request.method, request.url.path)]
        return httpx.Response(status, json=fixture(name))

    def body(self, index: int = -1) -> dict:
        return json.loads(self.requests[index].content)["data"]


def make(routes) -> tuple[DuffelSupplier, FakeDuffel]:
    fake = FakeDuffel(routes)
    return DuffelSupplier(TOKEN, client=httpx.Client(transport=httpx.MockTransport(fake))), fake


SEARCH = {("POST", "/air/offer_requests"): (201, "offer_request_response")}
GET_OFFER = {("GET", f"/air/offers/{OFFER_ID}"): (200, "offer_response")}
ORDER = {("POST", "/air/orders"): (201, "order_response")}
CANCEL = {
    ("POST", "/air/order_cancellations"): (201, "order_cancellation_quote"),
    ("POST", f"/air/order_cancellations/{CANCELLATION_ID}/actions/confirm"): (200, "order_cancellation_confirmed"),
}


def search(supplier, **query):
    return supplier.search(OptionKind.FLIGHT, origin="BLR", destination="Goa", date="2026-12-04", **query)


def test_live_tokens_are_refused():
    with pytest.raises(ValueError, match="test-mode"):
        DuffelSupplier("duffel_live_abc")
    with pytest.raises(ValueError):
        DuffelSupplier("")


def test_search_sends_a_v2_offer_request():
    supplier, fake = make(SEARCH)
    search(supplier)
    request = fake.requests[0]
    assert request.headers["Duffel-Version"] == "v2"
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert request.url.params["return_offers"] == "true"
    assert fake.body(0)["slices"] == [{"origin": "BLR", "destination": "GOI", "departure_date": "2026-12-04"}]
    assert fake.body(0)["passengers"] == [{"type": "adult"}]


def test_search_keeps_only_priceable_direct_offers_cheapest_first_by_time():
    supplier, _ = make(SEARCH)
    options = search(supplier)
    # the connecting offer and the CHF offer (no fixed rate) are dropped
    assert [option.id for option in options] == [OPTION_ID, "flight:duffel:off_00009htYpSCXrwaB9Dn003"]


def test_offer_maps_to_an_option_with_local_times_and_inr_price():
    supplier, _ = make(SEARCH)
    option = search(supplier)[0]
    assert option.price_paise == rupees(75 * 83)
    assert option.start.tzinfo == ZoneInfo("Asia/Kolkata") and option.start.hour == 7
    assert option.end - option.start == timedelta(minutes=85)
    assert option.attrs[Attr.FLIGHT_NO] == "ZZ 5120" and option.attrs[Attr.DURATION_MIN] == 85
    assert option.attrs[Attr.ORIGIN] == "BLR" and option.attrs[Attr.DESTINATION_CITY] == "Goa"
    assert option.attrs[Attr.INTERNATIONAL] is False and option.attrs[Attr.RED_EYE] is False
    assert option.attrs[DuffelAttr.OFFER_ID] == OFFER_ID
    assert "not live" in option.attrs[DuffelAttr.RATE_NOTE]
    assert option.supplier == "duffel (test mode)"


def test_conditions_become_fees_and_missing_conditions_fail_closed():
    supplier, _ = make(SEARCH)
    allowed, red_eye = search(supplier)
    assert allowed.policy[PolicyKey.CHANGE_FEE] == rupees(10 * 83)
    assert allowed.policy[PolicyKey.CANCEL_FEE] == rupees(20 * 83)
    # unknown change terms and a non-refundable fare risk the whole fare
    assert red_eye.attrs[Attr.RED_EYE] is True
    assert red_eye.policy[PolicyKey.CHANGE_FEE] == red_eye.price_paise == rupees(50 * 90)
    assert red_eye.policy[PolicyKey.CANCEL_FEE] == red_eye.price_paise


def test_time_of_day_filter_applies_to_local_departure():
    supplier, _ = make(SEARCH)
    assert [o.id for o in search(supplier, time_of_day=TimeOfDay.MORNING)] == [OPTION_ID]
    assert [o.attrs[Attr.RED_EYE] for o in search(supplier, time_of_day=TimeOfDay.NIGHT)] == [True]


def test_bad_time_of_day_fails_before_the_network():
    supplier, fake = make(SEARCH)
    with pytest.raises(ValueError):
        search(supplier, time_of_day="teatime")
    assert fake.requests == []


def test_only_flights_are_searchable():
    supplier, _ = make({})
    with pytest.raises(ValueError, match="only sells flights"):
        supplier.search(OptionKind.STAY, city="goa")


def test_get_and_reprice_fetch_the_live_offer():
    supplier, fake = make(GET_OFFER)
    assert supplier.reprice(OPTION_ID) == rupees(75 * 83)
    assert supplier.get(OPTION_ID).id == OPTION_ID
    assert fake.requests[0].method == "GET"


def test_get_rejects_ids_that_are_not_duffel_offers():
    supplier, fake = make({})
    with pytest.raises(OptionNotFound):
        supplier.get("flight:6E512:2026-12-04")
    assert fake.requests == []


def test_http_errors_become_supplier_errors_without_leaking_the_token():
    supplier, _ = make({("GET", f"/air/offers/{OFFER_ID}"): (404, "error_not_found")})
    with pytest.raises(OptionNotFound, match="not_found"):
        supplier.get(OPTION_ID)
    supplier, _ = make({("GET", f"/air/offers/{OFFER_ID}"): (422, "error_offer_expired")})
    with pytest.raises(SupplierError, match="offer_no_longer_available") as raised:
        supplier.get(OPTION_ID)
    assert TOKEN not in str(raised.value)


def test_network_failure_becomes_a_supplier_error():
    def boom(request):
        raise httpx.ConnectError("down")

    supplier = DuffelSupplier(TOKEN, client=httpx.Client(transport=httpx.MockTransport(boom)))
    with pytest.raises(SupplierError, match="unreachable"):
        supplier.get(OPTION_ID)


def test_book_places_an_instant_order_for_the_offer_total():
    supplier, fake = make({**GET_OFFER, **ORDER})
    option = supplier.get(OPTION_ID)
    result = supplier.book(option, "sess-1")
    assert result == {"supplier_ref": ORDER_ID, "pnr": "RZPNX8"}
    body = fake.body()
    assert body["type"] == "instant" and body["selected_offers"] == [OFFER_ID]
    assert body["payments"] == [{"type": "balance", "currency": "USD", "amount": "75.00"}]
    assert body["passengers"][0]["id"] == "pas_00009hj8USM7Ncg31cBCLL"
    assert body["passengers"][0]["given_name"] == TEST_PASSENGER["given_name"]
    assert body["metadata"] == {"nomad_session_id": "sess-1"}


def test_book_refuses_when_the_fare_moved_and_creates_no_order():
    supplier, fake = make({**GET_OFFER, **ORDER})
    quoted = supplier.get(OPTION_ID)
    moved, moved_fake = make(
        {("GET", f"/air/offers/{OFFER_ID}"): (200, "offer_response_repriced"), **ORDER}
    )
    with pytest.raises(SupplierError, match="now costs"):
        moved.book(quoted, "sess-1")
    assert all(request.method == "GET" for request in moved_fake.requests)


def test_book_validates_inputs():
    supplier, _ = make({})
    with pytest.raises(TypeError):
        supplier.book("nope", "s")
    with pytest.raises(ValueError):
        supplier.book(make(GET_OFFER)[0].get(OPTION_ID), "")


def test_cancel_quotes_then_confirms_and_derives_the_fee():
    supplier, fake = make({**GET_OFFER, **CANCEL})
    option = supplier.get(OPTION_ID)
    outcome = supplier.cancel(SupplierBooking(option, ORDER_ID))
    assert [(r.method, r.url.path) for r in fake.requests[1:]] == list(CANCEL)
    assert fake.body(1) == {"order_id": ORDER_ID}
    refund = rupees(55 * 83)
    assert outcome == {"fee_paise": option.price_paise - refund, "refund_paise": refund}
    assert outcome["fee_paise"] == rupees(20 * 83)  # matches the offer's refund penalty


def test_cancel_without_a_refund_quote_confirms_nothing():
    supplier, fake = make(
        {**GET_OFFER, ("POST", "/air/order_cancellations"): (201, "order_cancellation_no_quote")}
    )
    booking = SupplierBooking(supplier.get(OPTION_ID), ORDER_ID)
    with pytest.raises(SupplierError, match="no refund quote"):
        supplier.cancel(booking)
    assert not any("confirm" in request.url.path for request in fake.requests)


def test_cancel_that_duffel_does_not_confirm_is_an_error():
    routes = {**GET_OFFER, **CANCEL}
    routes[("POST", f"/air/order_cancellations/{CANCELLATION_ID}/actions/confirm")] = (
        200,
        "order_cancellation_quote",  # confirmed_at still null
    )
    supplier, _ = make(routes)
    with pytest.raises(SupplierError, match="did not confirm"):
        supplier.cancel(SupplierBooking(supplier.get(OPTION_ID), ORDER_ID))


def test_flights_have_no_nights():
    supplier, _ = make(GET_OFFER)
    with pytest.raises(ValueError, match="nights"):
        supplier.cancel(SupplierBooking(supplier.get(OPTION_ID), ORDER_ID), nights=["2026-12-04"])


@pytest.mark.parametrize(
    ("amount", "currency", "paise"),
    [("100.00", "USD", 830_000), ("10.00", "GBP", 105_000), ("0.01", "INR", 1), ("1.005", "INR", 101)],
)
def test_currency_conversion_uses_fixed_rates(amount, currency, paise):
    assert to_paise(amount, currency) == paise


def test_unknown_currency_is_refused():
    with pytest.raises(SupplierError, match="CHF"):
        to_paise("10.00", "CHF")


def test_rate_table_is_decimal_not_float():
    assert all(isinstance(rate, Decimal) for rate in FIXED_INR_RATES.values())


def test_composite_routes_flights_to_duffel_and_the_rest_to_simulated():
    duffel, fake = make({**SEARCH, **GET_OFFER, **ORDER})
    simulated = SimulatedSupplier()
    composite = CompositeSupplier(duffel, simulated)
    assert composite.search(OptionKind.FLIGHT, origin="BLR", destination="GOI", date="2026-12-04")
    assert composite.search(OptionKind.STAY, city="goa", check_in="2026-12-04", check_out="2026-12-05")
    assert composite.get(OPTION_ID).supplier == "duffel (test mode)"
    assert composite.book(composite.get(OPTION_ID), "s")["supplier_ref"] == ORDER_ID
    stay = composite.search(OptionKind.STAY, city="goa", check_in="2026-12-04", check_out="2026-12-05")[0]
    assert composite.get(stay.id).supplier == simulated.label
    with pytest.raises(OptionNotFound):
        composite.get("cruise:x")
