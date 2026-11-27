"""Shared world for the booking, finale and MCP tests: one service over an in-memory database.

The anchor Friday F is fixed so option ids are literals, and `today` is the Monday before it so
that "friday" resolves to F exactly as the supplier's anchor rule does.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from nomad_mcp.booking import BookingService
from nomad_mcp.config import load_settings
from nomad_mcp.constants import UtteranceSource
from nomad_mcp.db import Clock, connect
from nomad_mcp.receipts import ReceiptSigner
from nomad_mcp.suppliers import SimulatedSupplier

FRIDAY = date(2026, 12, 4)
TODAY = date(2026, 11, 30)
BUDGET_RUPEES = 50_000
PAISE = 100


def day(offset: int) -> str:
    return (FRIDAY + timedelta(days=offset)).isoformat()


def flight_out(offset: int = 0) -> str:
    return f"flight:6E512:{day(offset)}"


def flight_back(code: str = "6E6341") -> str:
    return f"flight:{code}:{day(3)}"


def stay(hotel: str, first: int = 0, last: int = 3) -> str:
    return f"stay:{hotel}:{day(first)}:{day(last)}"


CASA = stay("casa-calangute")
SEA_BREEZE = stay("sea-breeze-candolim")
KAYAKING = f"activity:kayaking:{day(2)}"


@dataclass
class World:
    service: BookingService
    supplier: SimulatedSupplier
    clock: Clock
    session_id: str
    _keys: itertools.count = field(default_factory=itertools.count)

    def key(self) -> str:
        return f"key-{next(self._keys)}"

    def traveller_says(self, text: str) -> None:
        """What the voice shell does for every final transcript."""
        self.service.sessions.record_utterance(self.session_id, text, UtteranceSource.VOICE_SHELL)

    def balances(self) -> dict[str, int]:
        return self.service.ledger.balances(self.session_id)

    def rupees(self) -> dict[str, int]:
        return {account: paise // PAISE for account, paise in self.balances().items()}

    def hold(self, *option_ids: str) -> dict[str, Any]:
        return self.service.hold(self.session_id, list(option_ids), self.key())

    def hold_and_commit(self, *option_ids: str, words: str = "yes book it") -> dict[str, Any]:
        held = self.hold(*option_ids)
        assert held["ok"], held
        self.traveller_says(words)
        done = self.service.commit(self.session_id, held["hold_id"], held["token"], words, self.key())
        assert done["ok"], done
        return done

    def propose(self, action: str, booking_id: str, **kwargs: Any) -> dict[str, Any]:
        return self.service.propose_change(self.session_id, action, booking_id, **kwargs)

    def apply(self, proposal: dict[str, Any], words: str = "yes do it") -> dict[str, Any]:
        self.traveller_says(words)
        return self.service.apply_change(self.session_id, proposal["change_id"], proposal["token"], words, self.key())

    def closed_booking_id(self, option_id: str) -> str:
        itinerary = self.service.get_itinerary(self.session_id)
        matches = [b["booking_id"] for b in itinerary["closed_bookings"] if b["option_id"] == option_id]
        assert len(matches) == 1, (option_id, itinerary["closed_bookings"])
        return matches[0]

    def booking_id(self, option_id: str) -> str:
        itinerary = self.service.get_itinerary(self.session_id)
        matches = [b["booking_id"] for b in itinerary["bookings"] if b["option_id"] == option_id]
        assert len(matches) == 1, (option_id, itinerary["bookings"])
        return matches[0]


def make_world(
    budget_rupees: int | None = BUDGET_RUPEES, *, supplier: SimulatedSupplier | None = None, **env: str
) -> World:
    settings = load_settings({"AGENT": "rules", **env})
    clock = Clock()
    supplier = supplier or SimulatedSupplier(anchor=FRIDAY)
    service = BookingService.create(
        settings,
        conn=connect(":memory:"),
        clock=clock,
        supplier=supplier,
        signer=ReceiptSigner.from_base64(ReceiptSigner.generate_key_base64()),
        today=lambda: TODAY,
    )
    session_id = service.sessions.create_session().session_id
    if budget_rupees is not None:
        update = service.update_profile(session_id, budget_inr=budget_rupees, home_city="Bangalore")
        assert update["ok"], update
    return World(service, supplier, clock, session_id)
