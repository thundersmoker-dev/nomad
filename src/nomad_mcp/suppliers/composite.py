"""Real flights from one supplier, everything else from another (Duffel has no hotels)."""

from __future__ import annotations

from datetime import date
from typing import Any

from nomad_mcp.constants import OptionKind
from nomad_mcp.suppliers.base import (
    BookResult,
    CancelResult,
    Option,
    OptionNotFound,
    Supplier,
    SupplierBooking,
)
from nomad_mcp.suppliers.simulated import ID_SEPARATOR


class CompositeSupplier:
    def __init__(self, flights: Supplier, rest: Supplier) -> None:
        self._flights = flights
        self._rest = rest
        self.label = f"{flights.label} flights, {rest.label} stays and activities"

    @property
    def anchor(self) -> date | None:
        """The simulated side's Friday, which moves with the calendar; None if `rest` has none."""
        return getattr(self._rest, "anchor", None)

    def search(self, kind: str, **query: Any) -> list[Option]:
        return self._for_kind(kind).search(kind, **query)

    def get(self, option_id: str) -> Option:
        return self._for_id(option_id).get(option_id)

    def reprice(self, option_id: str) -> int:
        return self._for_id(option_id).reprice(option_id)

    def book(self, option: Option, session_id: str) -> BookResult:
        return self._for_kind(option.kind).book(option, session_id)

    def cancel(
        self, booking: SupplierBooking, nights: list[str] | None = None, *, as_change: bool = False
    ) -> CancelResult:
        return self._for_kind(booking.option.kind).cancel(booking, nights, as_change=as_change)

    def _for_kind(self, kind: str) -> Supplier:
        if kind not in OptionKind.ALL:
            raise ValueError(f"unknown option kind {kind!r}")
        return self._flights if kind == OptionKind.FLIGHT else self._rest

    def _for_id(self, option_id: str) -> Supplier:
        if not isinstance(option_id, str) or not option_id:
            raise ValueError("option_id must be a non-empty string")
        kind = option_id.split(ID_SEPARATOR)[0]
        if kind not in OptionKind.ALL:
            raise OptionNotFound(f"no such option {option_id!r}")
        return self._for_kind(kind)
