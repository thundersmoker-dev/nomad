"""Destination guidance for any MCP client, independent of booking or authentication."""
from datetime import date
from functools import lru_cache
from statistics import mean

import airportsdata
import httpx

WEATHER_SOURCE = "https://open-meteo.com/en/docs/historical-weather-api"
VISA_SOURCE = "https://www.iatatravelcentre.com/"


@lru_cache(maxsize=1)
def airports():
    return airportsdata.load("IATA")


@lru_cache(maxsize=256)
def seasonal_weather(latitude, longitude, month):
    response = httpx.get("https://archive-api.open-meteo.com/v1/archive", params={
        "latitude": latitude, "longitude": longitude, "timezone": "auto",
        "start_date": "2015-01-01", "end_date": "2024-12-31",
        "daily": "temperature_2m_min,temperature_2m_max,precipitation_sum",
    }, timeout=8)
    response.raise_for_status()
    daily = response.json()["daily"]
    indexes = [i for i, day in enumerate(daily["time"]) if int(day[5:7]) == month]
    values = {}
    for field in ("temperature_2m_min", "temperature_2m_max", "precipitation_sum"):
        samples = [daily[field][i] for i in indexes if daily[field][i] is not None]
        if not samples:
            raise ValueError("No historical samples")
        values[field] = round(mean(samples), 1)
    return values


def travel_guidance(destination_airport, arrival_date, passport_country=None, transit_airports=None):
    catalog = airports()
    code = destination_airport.strip().upper()
    transit = [airport.strip().upper() for airport in transit_airports or []]
    if any(airport not in catalog for airport in [code, *transit]):
        return {"ok": False, "say": "Use valid three-letter destination and transit airport codes."}
    try:
        arrival = date.fromisoformat(arrival_date)
    except ValueError:
        return {"ok": False, "say": "Give the local arrival date as YYYY-MM-DD."}
    airport = catalog[code]
    visa = {
        "status": "verification_required" if passport_country else "passport_country_needed",
        "passport_country": passport_country,
        "destination_country": airport["country"],
        "transit": [{"airport": stop, "country": catalog[stop]["country"]} for stop in transit],
        "source_url": VISA_SOURCE,
        "guidance": "Verify entry and transit requirements for the traveller's passport, travel purpose, and connections. Visa eligibility was not determined by Nomad.",
    }
    try:
        weather = {
            "status": "historical_average", "month": arrival.month, "years": "2015-2024",
            "temperature_unit": "C", "precipitation_unit": "mm/day", "source_url": WEATHER_SOURCE,
            **seasonal_weather(airport["lat"], airport["lon"], arrival.month),
        }
    except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError):
        weather = {"status": "unavailable", "source_url": WEATHER_SOURCE}
    return {"ok": True, "airport": code, "city": airport["city"], "arrival_date": arrival.isoformat(),
            "weather": weather, "visa": visa}
