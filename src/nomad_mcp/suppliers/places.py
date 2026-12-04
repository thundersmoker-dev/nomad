"""Airports and cities the suppliers understand, loaded from data/places.json."""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

import airportsdata

from nomad_mcp.suppliers.base import UnknownPlace

DATA_DIR = Path(__file__).parent / "data"
_IATA_LENGTH = 3


@lru_cache(maxsize=1)
def _home_city_index() -> frozenset[str]:
    airports = airportsdata.load("IATA")
    return frozenset(
        " ".join(value.lower().split())
        for code, entry in airports.items()
        for value in (code, entry.get("city", ""))
        if value
    )


def is_known_city(text: str) -> bool:
    try:
        Places().city(text)
        return True
    except UnknownPlace:
        return isinstance(text, str) and " ".join(text.lower().split()) in _home_city_index()


@dataclass(frozen=True)
class Airport:
    code: str
    city_key: str
    zone: ZoneInfo
    country: str


@dataclass(frozen=True)
class City:
    key: str
    name: str
    zone: ZoneInfo


class Places:
    def __init__(self, data_dir: Path = DATA_DIR) -> None:
        raw = json.loads((data_dir / "places.json").read_text(encoding="utf-8"))
        self._cities = {
            key: City(key, entry["name"], ZoneInfo(entry["tz"])) for key, entry in raw["cities"].items()
        }
        self._airports = {
            code: Airport(code, entry["city"], ZoneInfo(entry["tz"]), entry["country"])
            for code, entry in raw["airports"].items()
        }
        self._aliases = dict(raw["aliases"])
        self._airport_of_city = {airport.city_key: airport for airport in self._airports.values()}

    def city(self, text: str) -> City:
        """'Bangalore', 'goa' or an airport code such as 'GOI' -> the city."""
        key = self._clean(text)
        key = self._aliases.get(key, key)
        if key in self._cities:
            return self._cities[key]
        airport = self._airports.get(key.upper())
        if airport is not None:
            return self._cities[airport.city_key]
        known = ", ".join(city.name for city in self._cities.values())
        raise UnknownPlace(f"I don't know the place {text!r}. I can search {known}.")

    def airport(self, text: str) -> Airport:
        """'BLR', 'Bengaluru' or 'bangalore' -> the airport."""
        key = self._clean(text)
        if len(key) == _IATA_LENGTH and key.upper() in self._airports:
            return self._airports[key.upper()]
        return self._airport_of_city[self.city(text).key]

    def airport_by_code(self, code: str) -> Airport:
        if code not in self._airports:
            raise UnknownPlace(f"unknown airport {code!r}")
        return self._airports[code]

    @staticmethod
    def _clean(text: object) -> str:
        if not isinstance(text, str) or not text.strip():
            raise UnknownPlace(f"place must be a non-empty string, got {text!r}")
        return " ".join(text.lower().split())
