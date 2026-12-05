"""SerpApi Google Flights adapter against a recorded real BLR->GOI response. No test touches the network."""

import json
from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from nomad_mcp.constants import OptionKind
from nomad_mcp.money import rupees
from nomad_mcp.suppliers import SupplierBooking
from nomad_mcp.suppliers.base import Attr, OptionNotFound, PolicyKey, SupplierError, TimeOfDay, UnknownPlace
from nomad_mcp.suppliers.serpapi import (
    ASSUMED_CANCEL_FEE,
    ASSUMED_CHANGE_FEE,
    CACHE_SECONDS,
    SerpApiSupplier,
)

FIXTURE = Path(__file__).parent / "fixtures" / "serpapi" / "flights_blr_goi.json"
KEY = "serp_unit_key"
DAY = date(2026, 12, 4)
IX_1386 = "flight:serpapi:BLR:GOI:2026-12-04:1745:IX1386"


class FakeSerpApi:
    def __init__(self, status: int = 200, body: object = None) -> None:
        self.status = status
        self.body = json.loads(FIXTURE.read_text()) if body is None else body
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status, json=self.body)


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def make(fake: FakeSerpApi | None = None) -> tuple[SerpApiSupplier, FakeSerpApi, Clock]:
    fake = fake or FakeSerpApi()
    clock = Clock()
    supplier = SerpApiSupplier(KEY, client=httpx.Client(transport=httpx.MockTransport(fake)), clock=clock)
    return supplier, fake, clock


def search(supplier, **query):
    return supplier.search(OptionKind.FLIGHT, origin="Bangalore", destination="Goa", date=DAY, **query)


def test_search_asks_google_flights_for_one_way_all_stop_rupee_fares_from_india():
    supplier, fake, _ = make()

    search(supplier)

    params = fake.requests[0].url.params
    assert params["engine"] == "google_flights" and params["type"] == "2" and params["stops"] == "0"
    assert (params["departure_id"], params["arrival_id"], params["outbound_date"]) == ("BLR", "GOI", "2026-12-04")
    assert (params["currency"], params["gl"]) == ("INR", "in")


def test_unknown_city_resolves_then_reprices_after_a_supplier_restart():
    original = json.loads(FIXTURE.read_text(encoding="utf-8"))["best_flights"][0]
    original["flights"][0]["arrival_airport"] = {"id": "SIN", "time": "2026-12-04 23:30"}
    requests = []

    def respond(request):
        params = request.url.params
        requests.append(params["engine"])
        if params["engine"] == "google_flights_autocomplete":
            assert params["q"] == "singapore"
            return httpx.Response(200, json={"suggestions": [
                {"name": "Changi Airport", "airports": [{"id": "SIN", "city": "Singapore"}]},
                {"name": "Nearby airports", "airports": [{"id": "JHB", "city": "Johor Bahru"}]},
            ]})
        assert params["arrival_id"] == "SIN"
        return httpx.Response(200, json={"best_flights": [original]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        supplier = SerpApiSupplier(KEY, client=client)
        [option] = supplier.search(OptionKind.FLIGHT, origin="Bengaluru", destination="Singapore", date=DAY)
        assert option.end.tzinfo == ZoneInfo("Asia/Singapore")
        assert option.attrs[Attr.DESTINATION_CITY] == "Singapore"
        assert supplier.search(OptionKind.FLIGHT, origin="BLR", destination="Singapore", date=DAY) == [option]
        restarted = SerpApiSupplier(KEY, client=client)
        assert restarted.reprice(option.id) == option.price_paise
        booked = restarted.book(option, "test-session")
        cancelled = restarted.cancel(SupplierBooking(option, booked["supplier_ref"], booked["pnr"]))
        assert sum(cancelled.values()) == option.price_paise
    assert requests == ["google_flights_autocomplete", "google_flights", "google_flights"]


def test_multiple_airports_require_a_choice_before_spending_a_fare_search():
    fake = FakeSerpApi(body={"suggestions": [{
        "name": "Tokyo", "airports": [{"id": "HND", "name": "Haneda"}, {"id": "NRT", "name": "Narita"}],
    }]})
    supplier, _, _ = make(fake)
    with pytest.raises(UnknownPlace, match=r"Haneda \(HND\).*Narita \(NRT\)"):
        supplier.search(OptionKind.FLIGHT, origin="Bengaluru", destination="Tokyo", date=DAY)
    assert [request.url.params["engine"] for request in fake.requests] == ["google_flights_autocomplete"]


def test_unrelated_airport_suggestions_are_not_offered_as_matches():
    fake = FakeSerpApi(body={"suggestions": [{
        "name": "Fort Lauderdale", "airports": [{"id": "FLL", "name": "Fort Lauderdale"}],
    }]})
    supplier, _, _ = make(fake)
    with pytest.raises(UnknownPlace, match="couldn't find an airport") as error:
        supplier.search(OptionKind.FLIGHT, origin="Bengaluru", destination="Atlantis", date=DAY)
    assert "FLL" not in str(error.value)
    assert [request.url.params["engine"] for request in fake.requests] == ["google_flights_autocomplete"]


def test_real_indian_flights_become_options_in_local_time_and_paise():
    supplier, _, _ = make()

    options = search(supplier)
    ix = next(option for option in options if option.id == IX_1386)
    assert ix.attrs[Attr.AIRLINE_LOGO] == "https://www.gstatic.com/flights/airline_logos/70px/IX.png"
    assert ix.attrs[Attr.AIRCRAFT] == "Boeing 737MAX 8 Passenger"
    assert ix.attrs[Attr.TRAVEL_CLASS] == "Economy"

    assert ix.price_paise == rupees(5454)
    assert ix.start.isoformat() == "2026-12-04T17:45:00+05:30" and ix.start.tzinfo == ZoneInfo("Asia/Kolkata")
    assert ix.attrs[Attr.AIRLINE] == "Air India Express" and ix.attrs[Attr.FLIGHT_NO] == "IX 1386"
    assert ix.attrs[Attr.DURATION_MIN] == 85 and ix.attrs[Attr.INTERNATIONAL] is False
    assert ix.city == "Goa" and ix.attrs[Attr.ORIGIN_CITY] == "Bengaluru"
    assert {option.attrs[Attr.AIRLINE] for option in options} >= {"IndiGo", "Air India Express"}


def test_connected_fare_keeps_the_full_route_and_survives_lookup():
    supplier, _, _ = make()

    assert all(option.attrs[Attr.DESTINATION] == "GOI" and option.attrs[Attr.ORIGIN] == "BLR" for option in search(supplier))
    connecting, = [o for o in search(supplier) if o.attrs["layovers"]]
    stop, = connecting.attrs["layovers"]
    assert stop["airport"] == "MAA" and stop["minutes"] == 60
    assert "via" in connecting.title and supplier.get(connecting.id).id == connecting.id


def test_options_come_in_departure_order_and_filter_by_time_of_day():
    supplier, _, _ = make()

    options = search(supplier)
    evening = search(supplier, time_of_day=TimeOfDay.EVENING)

    assert [option.start for option in options] == sorted(option.start for option in options)
    assert evening and all(17 <= option.start.hour < 21 for option in evening)


def test_a_route_and_day_is_fetched_once_while_fresh_so_the_free_quota_lasts():
    supplier, fake, clock = make()

    search(supplier)
    supplier.reprice(IX_1386)
    supplier.get(IX_1386)
    assert len(fake.requests) == 1

    clock.now = CACHE_SECONDS + 1
    supplier.reprice(IX_1386)
    assert len(fake.requests) == 2


def test_get_finds_a_flight_by_id_alone_after_a_restart():
    supplier, fake, _ = make()  # nothing searched yet

    assert supplier.get(IX_1386).price_paise == rupees(5454)
    assert fake.requests[0].url.params["outbound_date"] == "2026-12-04"


def test_a_flight_no_longer_listed_is_not_found():
    supplier, _, _ = make()

    with pytest.raises(OptionNotFound):
        supplier.get("flight:serpapi:BLR:GOI:2026-12-04:0600:6E9999")
    for bad in ("flight:duffel:off_1", "flight:serpapi:BLR:GOI", "flight:serpapi:BLR:GOI:not-a-day:0600:6E1"):
        with pytest.raises(OptionNotFound):
            supplier.get(bad)


def test_booking_reprices_first_and_refuses_a_changed_fare():
    supplier, fake, clock = make()
    option = supplier.get(IX_1386)

    booked = supplier.book(option, "session-1")
    assert booked["supplier_ref"].startswith("serpapi-sim-") and booked["pnr"] is None

    fake.body["best_flights"][0]["price"] = 5999
    clock.now = CACHE_SECONDS + 1
    with pytest.raises(SupplierError, match="now costs"):
        supplier.book(option, "session-1")


def test_cancel_and_change_use_the_assumed_fees_labelled_on_the_option():
    supplier, _, _ = make()
    option = supplier.get(IX_1386)
    booking = SupplierBooking(option, "serpapi-sim-x")

    assert option.policy == {PolicyKey.CHANGE_FEE: ASSUMED_CHANGE_FEE, PolicyKey.CANCEL_FEE: ASSUMED_CANCEL_FEE}
    assert "assumed" in option.attrs["fee_note"]
    assert supplier.cancel(booking) == {"fee_paise": ASSUMED_CANCEL_FEE, "refund_paise": rupees(5454) - ASSUMED_CANCEL_FEE}
    assert supplier.cancel(booking, as_change=True)["fee_paise"] == ASSUMED_CHANGE_FEE


def test_no_flights_on_a_route_is_an_empty_result_not_a_failure():
    supplier, _, _ = make(FakeSerpApi(body={"error": "Google Flights hasn't returned any results for this query."}))

    assert search(supplier) == []


@pytest.mark.parametrize(
    ("status", "body"),
    [(401, {"error": "Invalid API key. Your API key should be here: https://serpapi.com/manage-api-key"}),
     (200, {"error": "Your account has run out of searches."}),
     (500, {})],
)
def test_supplier_failures_are_reported_without_leaking_the_key(status, body):
    supplier, _, _ = make(FakeSerpApi(status=status, body=body))

    with pytest.raises(SupplierError) as raised:
        search(supplier)
    assert KEY not in str(raised.value)


def test_an_unknown_time_of_day_is_refused_before_a_search_is_spent():
    supplier, fake, _ = make()

    with pytest.raises(ValueError):
        search(supplier, time_of_day="brunch")
    assert fake.requests == []


def test_only_flights_and_a_key_are_accepted():
    supplier, _, _ = make()

    with pytest.raises(ValueError):
        supplier.search(OptionKind.STAY, city="Goa")
    with pytest.raises(ValueError):
        SerpApiSupplier("  ")


def test_an_offer_without_a_price_is_skipped_and_logged_plainly(caplog):
    body = json.loads(FIXTURE.read_text())
    del body["best_flights"][0]["price"]
    supplier, _, _ = make(FakeSerpApi(body=body))

    options = search(supplier)

    assert IX_1386 not in {option.id for option in options} and len(options) == 10
    assert "has no price" in caplog.text

def test_short_connection_filtered_but_overnight_retained():
    fake = FakeSerpApi()
    offer = next(o for o in fake.body["best_flights"] + fake.body["other_flights"] if len(o["flights"]) == 2)
    supplier, _, _ = make(fake)
    departure = offer["flights"][1]["departure_airport"]
    departure["time"] = "2026-12-04 18:54"
    assert supplier._offer_to_option_or_none(offer) is None
    departure["time"] = "2026-12-05 08:00"
    offer["flights"][1]["arrival_airport"]["time"] = "2026-12-05 09:30"
    option = supplier._offer_to_option(offer)
    assert option.attrs["layovers"][0]["overnight"]
    assert option.attrs["layovers"][0]["minutes"] == 845
