"""Suppliers: where flights, stays and activities come from."""

from __future__ import annotations

from datetime import date

from nomad_mcp.config import Settings
from nomad_mcp.constants import DUFFEL_TEST_TOKEN_PREFIX, FlightsSource
from nomad_mcp.suppliers.base import Attr, Option, PolicyKey, Supplier, SupplierBooking
from nomad_mcp.suppliers.composite import CompositeSupplier
from nomad_mcp.suppliers.duffel import DuffelSupplier
from nomad_mcp.suppliers.serpapi import SerpApiSupplier
from nomad_mcp.suppliers.simulated import SimulatedSupplier

__all__ = [
    "Attr",
    "CompositeSupplier",
    "DuffelSupplier",
    "Option",
    "PolicyKey",
    "SerpApiSupplier",
    "SimulatedSupplier",
    "Supplier",
    "SupplierBooking",
    "get_supplier",
]


def available_flight_sources(settings: Settings) -> list[str]:
    sources = [FlightsSource.SIMULATED]
    if getattr(settings, "serpapi_key", None):
        sources.append(FlightsSource.SERPAPI)
    if (getattr(settings, "duffel_token", None) or "").startswith(DUFFEL_TEST_TOKEN_PREFIX):
        sources.append(FlightsSource.DUFFEL)
    return sources


def get_supplier(settings: Settings, anchor: date | None = None) -> Supplier:
    """Simulated everything by default; FLIGHTS_SOURCE=duffel or serpapi swaps in real flights only."""
    simulated = SimulatedSupplier(anchor)
    if settings.flights_source == FlightsSource.SIMULATED:
        return simulated
    if settings.flights_source == FlightsSource.DUFFEL:
        if not (settings.duffel_token or "").startswith(DUFFEL_TEST_TOKEN_PREFIX):
            raise ValueError("FLIGHTS_SOURCE=duffel needs a test-mode DUFFEL_TOKEN")
        return CompositeSupplier(DuffelSupplier(settings.duffel_token), simulated)
    if settings.flights_source == FlightsSource.SERPAPI:
        if settings.serpapi_key is None:
            raise ValueError("FLIGHTS_SOURCE=serpapi needs SERPAPI_KEY")
        return CompositeSupplier(SerpApiSupplier(settings.serpapi_key), simulated)
    raise ValueError(f"unknown flights source {settings.flights_source!r}")
