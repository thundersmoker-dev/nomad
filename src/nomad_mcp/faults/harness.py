"""The fault-replay harness: a world per run, invariants after every step, results for the report.

A `Run` wraps one BookingService over its own in-memory database and one SimulatedSupplier whose
failure hooks the faults pull. Every response goes through `Run.record`, which checks, each time:

* the six accounts sum to the budget, none is negative (zero drift);
* what is committed equals the bookings the service lists;
* the supplier holds exactly the bookings the service lists (no duplicate, no orphan);
* every receipt still verifies against the public key;
* every rupee figure the response says or displays is backed by a receipt (what the checker enforces);
* when the clock has not been tampered with, no rule violation in the itinerary went unreported
  and no money sits in limbo (held = live holds + replacement proposals).

A fault passes when its guarantee holds, so each scenario states what it expects and fails loudly
with `FaultFailure` when the service does something else. Exceptions the service raises on purpose
(a broken ledger invariant) are failures too, never swallowed.
"""

from __future__ import annotations

import itertools
import json
import logging
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from nomad_mcp.booking import BookingService
from nomad_mcp.config import Settings, load_settings
from nomad_mcp.constants import Account, ErrorCode, UtteranceSource
from nomad_mcp.db import Clock, connect
from nomad_mcp.faults.scripts import Trip, build_trips
from nomad_mcp.money import PAISE_PER_RUPEE
from nomad_mcp.receipts import ReceiptSigner
from nomad_mcp.suppliers import SimulatedSupplier
from nomad_mcp.voice.checker import check

logger = logging.getLogger(__name__)

# One Friday for every run, so reports are reproducible. `today` is the Monday before it, which makes
# the date words "friday" resolve to F exactly as the supplier's anchor rule does.
ANCHOR_FRIDAY = date(2026, 12, 4)
DAYS_FROM_TODAY_TO_FRIDAY = 4

SupplierDecorator = Callable[[SimulatedSupplier], Any]
ResponseKey = tuple[str, str, tuple[str, ...]]


class FaultFailure(AssertionError):
    """A guarantee did not hold. The message says which one and after which step."""


class Metric:
    DRIFT_PAISE = "drift_paise"
    DUPLICATE_BOOKINGS = "duplicate_bookings"
    UNREPORTED_VIOLATIONS = "unreported_violations"
    UNMATCHED_AMOUNTS = "unmatched_amounts"

    ALL = (DRIFT_PAISE, DUPLICATE_BOOKINGS, UNREPORTED_VIOLATIONS, UNMATCHED_AMOUNTS)


@dataclass(frozen=True)
class Fault:
    """One kind of thing that goes wrong, and the guarantee the service must keep when it does."""

    name: str
    guarantee: str
    scenario: Callable[[Run], None]
    decorate_supplier: SupplierDecorator | None = None


@dataclass(frozen=True)
class Step:
    label: str
    outcome: str  # "ok" or the error code
    balances_rupees: dict[str, int]


@dataclass
class RunResult:
    trip: str
    fault: str
    passed: bool
    failure: str | None
    steps: list[Step]
    metrics: dict[str, int]
    millis: int


def resolution_key(action: str, booking_id: str, nights: object) -> ResponseKey:
    """What a violation's resolution and an already-proposed follow-up change have in common."""
    return (action, booking_id, tuple(nights or ()))


class Run:
    def __init__(
        self,
        trip: Trip,
        service: BookingService,
        supplier: SimulatedSupplier,
        clock: Clock,
        session_id: str,
    ) -> None:
        for name, value in (("trip", trip), ("service", service), ("supplier", supplier), ("clock", clock)):
            if value is None:
                raise ValueError(f"{name} is required")
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("session_id must be a non-empty string")
        self.trip = trip
        self.service = service
        self.supplier = supplier
        self.clock = clock
        self.session_id = session_id
        self.steps: list[Step] = []
        self.metrics = {metric: 0 for metric in Metric.ALL}
        self._keys = itertools.count(1)
        self._booking_ids: dict[str, str] = {}
        self._reported_messages: set[str] = set()
        self._reported_resolutions: set[ResponseKey] = set()
        self._probe_receipt_ids: set[str] = set()
        self._sweeping = True

    # ---- session ----------------------------------------------------------------------

    @property
    def settings(self) -> Settings:
        return self.service.settings

    def adopt_session(self, session_id: str, budget_rupees: int | None = None) -> None:
        """Run on a session someone else created (the voice shell makes its own), funded like ours."""
        update = self.service.update_profile(
            session_id, budget_inr=budget_rupees or self.trip.budget_rupees, home_city="Bangalore"
        )
        self.expect(update["ok"], f"could not fund session {session_id}: {update}")
        self.session_id = session_id

    def key(self) -> str:
        return f"{self.trip.name}-key-{next(self._keys)}"

    def balances(self) -> dict[str, int]:
        return self.service.ledger.balances(self.session_id)

    def rupees(self) -> dict[str, int]:
        return {account: paise // PAISE_PER_RUPEE for account, paise in self.balances().items()}

    def price(self, option_id: str) -> int:
        return self.supplier.get(option_id).price_paise

    def base_total(self) -> int:
        return sum(self.price(option_id) for option_id in self.trip.base)

    def booking_id(self, option_id: str) -> str:
        if option_id not in self._booking_ids:
            raise FaultFailure(f"the scenario never saw {option_id} booked")
        return self._booking_ids[option_id]

    # ---- the traveller and the tools ----------------------------------------------------

    def traveller_says(self, words: str) -> None:
        """What the voice shell writes for every final transcript: the only way to confirm anything."""
        self.service.sessions.record_utterance(self.session_id, words, UtteranceSource.VOICE_SHELL)
        self.steps.append(Step(f"traveller says: {words}", "heard", self.rupees()))

    def search_flights(self, origin: str, destination: str, day: str) -> dict[str, Any]:
        return self.record("search_flights", self.service.search_flights(self.session_id, origin, destination, day))

    def hold(self, *option_ids: str, key: str | None = None) -> dict[str, Any]:
        response = self.service.hold(self.session_id, list(option_ids), key or self.key())
        return self.record("hold", response)

    def commit(self, held: dict[str, Any], words: str, key: str | None = None) -> dict[str, Any]:
        response = self.service.commit(self.session_id, held["hold_id"], held["token"], words, key or self.key())
        return self.record("commit", response)

    def propose(self, action: str, booking_id: str, **kwargs: Any) -> dict[str, Any]:
        response = self.service.propose_change(self.session_id, action, booking_id, **kwargs)
        return self.record(f"propose {action}", response)

    def apply(self, proposal: dict[str, Any], words: str, key: str | None = None) -> dict[str, Any]:
        response = self.service.apply_change(
            self.session_id, proposal["change_id"], proposal["token"], words, key or self.key()
        )
        return self.record("apply_change", response)

    def itinerary(self) -> dict[str, Any]:
        return self.record("get_itinerary", self.service.get_itinerary(self.session_id))

    def recommend(self, *option_ids: str) -> dict[str, Any]:
        return self.record("recommend", self.service.recommend(self.session_id, list(option_ids)))

    def set_budget(self, budget_rupees: int) -> dict[str, Any]:
        """The traveller states the figure out loud first: the server accepts no budget they did not say."""
        self.traveller_says(f"my budget is {budget_rupees} rupees")
        return self.record("update_profile", self.service.update_profile(self.session_id, budget_inr=budget_rupees))

    def confirm_refund(self, booking_id: str) -> int:
        """The supplier says the money is paid back; only now is it spendable again."""
        return self._confirm_refunds([booking_id])

    def confirm_all_refunds(self) -> int:
        """The supplier pays back everything pending on every cancelled booking. Returns the paise."""
        closed = [booking["booking_id"] for booking in self.itinerary()["closed_bookings"]]
        return self._confirm_refunds(closed)

    def _confirm_refunds(self, booking_ids: list[str]) -> int:
        """Each booking's refund is the amount the supplier says it paid, never what our books expect."""
        paid = 0
        for booking_id in booking_ids:
            supplier_ref = self.service.supplier_ref_for(self.session_id, booking_id)
            paid += self.service.confirm_refund(self.session_id, booking_id, self.supplier.pay_refund(supplier_ref))
        self.steps.append(Step("supplier confirms refund", "ok", self.rupees()))
        self.check_invariants("supplier confirms refund")
        return paid

    def reconcile(self) -> dict[str, Any]:
        return self.record("reconcile", self.service.reconcile(self.session_id))

    def book(self, *option_ids: str, words: str = "yes, book it") -> dict[str, Any]:
        """The happy path: hold, the traveller says yes, commit."""
        held = self.hold(*option_ids)
        self.expect_ok(held)
        self.traveller_says(words)
        done = self.commit(held, words)
        self.expect_ok(done)
        return done

    def book_base(self) -> dict[str, Any]:
        done = self.book(*self.trip.base)
        self.expect(not self.itinerary()["violations"], "the base trip must start rule-clean")
        return done

    def airline_cancels(self, option_id: str) -> dict[str, Any]:
        """The airline cancels on its side, then tells us: the order of the real webhook."""
        booking = next((b for b in self.supplier.live_bookings() if b.option.id == option_id), None)
        self.expect(booking is not None, f"{option_id} is not live at the supplier")
        refund = self.supplier.airline_cancel(booking)
        response = self.service.record_supplier_cancellation(self.session_id, self.booking_id(option_id), refund)
        return self.record("supplier cancels", response)

    # ---- expectations -------------------------------------------------------------------

    def expect(self, condition: object, message: str) -> None:
        if not condition:
            raise FaultFailure(message)

    def expect_ok(self, response: dict[str, Any]) -> dict[str, Any]:
        self.expect(response.get("ok"), f"expected success, got {response.get('error')}: {response.get('say')}")
        return response

    def expect_error(self, response: dict[str, Any], code: str) -> dict[str, Any]:
        self.expect(not response.get("ok"), f"expected {code}, but it succeeded: {response.get('say')}")
        self.expect(response.get("error") == code, f"expected {code}, got {response.get('error')}: {response.get('say')}")
        return response

    def expect_same_response(self, first: dict[str, Any], second: dict[str, Any], what: str) -> None:
        self.expect(_canonical(first) == _canonical(second), f"{what}: the retry returned a different answer")

    def expect_balances_unchanged(self, before: dict[str, int], what: str) -> None:
        self.expect(self.balances() == before, f"{what} moved money: {before} -> {self.balances()}")

    def expect_booked_once(self, *option_ids: str) -> None:
        for option_id in option_ids:
            count = self.supplier.booking_count(option_id)
            self.expect(count == 1, f"{option_id} is booked {count} times at the supplier, expected once")

    def expect_nothing_booked(self) -> None:
        self.expect(not self.service.itinerary_snapshot(self.session_id), "something is booked in the ledger")
        self.expect(not self.supplier.live_bookings(), "something is booked at the supplier")

    @contextmanager
    def paused_sweeps(self) -> Iterator[None]:
        """Stop the per-step check from calling get_itinerary, which would sweep expired holds early."""
        self._sweeping = False
        try:
            yield
        finally:
            self._sweeping = True

    # ---- recording and invariants -------------------------------------------------------

    def record(self, label: str, response: dict[str, Any]) -> dict[str, Any]:
        self._learn(response)
        problems = self._unbacked_amounts(response)
        outcome = "ok" if response.get("ok") else str(response.get("error"))
        self.steps.append(Step(label, outcome, self.rupees()))
        self.check_invariants(label, extra_problems=problems)
        return response

    def check_invariants(self, label: str, extra_problems: list[str] | None = None) -> None:
        problems = [*(extra_problems or []), *self._ledger_problems(), *self._supplier_problems()]
        problems += self._receipt_problems()
        if self._sweeping:
            problems += self._itinerary_problems()
        if problems:
            raise FaultFailure(f"after {label}: " + "; ".join(problems))

    def finish(self) -> None:
        """The closing statement must reconcile to the budget with nothing in limbo."""
        closing = self.reconcile()
        self.expect_ok(closing)
        self.expect(closing["reconciled"], f"the books do not reconcile: {closing['balances']}")
        self.expect(closing["sum_paise"] == closing["budget_paise"], "the closing sum differs from the budget")

    def _ledger_problems(self) -> list[str]:
        balances, budget = self.balances(), self.service.ledger.budget(self.session_id)
        drift = sum(balances.values()) - budget
        self.metrics[Metric.DRIFT_PAISE] = max(self.metrics[Metric.DRIFT_PAISE], abs(drift))
        problems = [f"the accounts sum to {drift} paise away from the budget"] if drift else []
        problems += [f"{account} is negative ({paise})" for account, paise in balances.items() if paise < 0]
        snapshot = self.service.itinerary_snapshot(self.session_id)
        listed = sum(booking["price_paise"] for booking in snapshot)
        if balances[Account.COMMITTED] != listed:
            problems.append(f"committed is {balances[Account.COMMITTED]} but the bookings add up to {listed}")
        return problems

    def _supplier_problems(self) -> list[str]:
        at_supplier = Counter(booking.option.title for booking in self.supplier.live_bookings())
        in_service = Counter(booking["title"] for booking in self.service.itinerary_snapshot(self.session_id))
        duplicates = sum(count - 1 for count in at_supplier.values() if count > 1)
        self.metrics[Metric.DUPLICATE_BOOKINGS] = max(self.metrics[Metric.DUPLICATE_BOOKINGS], duplicates)
        problems = [f"{title} is booked {count} times at the supplier" for title, count in at_supplier.items() if count > 1]
        if at_supplier != in_service:
            problems.append(f"supplier holds {dict(at_supplier)} but the service lists {dict(in_service)}")
        return problems

    def _receipt_problems(self) -> list[str]:
        receipts = self.service.receipts
        return [
            f"receipt {receipt.id} does not verify"
            for receipt in receipts.for_session(self.session_id)
            if not receipts.verify(receipt)
        ]

    def _speakable_amounts(self) -> set[int]:
        """The checker's allow-list, minus receipts only this harness asked for (its own get_itinerary probes)."""
        allowed: set[int] = set()
        for receipt in self.service.receipts.for_session(self.session_id):
            if receipt.id not in self._probe_receipt_ids:
                allowed.update(line.amount_paise for line in receipt.lines)
                allowed.update(receipt.balances.values())
        return allowed

    def _unbacked_amounts(self, response: dict[str, Any]) -> list[str]:
        allowed = self._speakable_amounts()
        problems = []
        for field_name in ("say", "display"):
            for amount in check(response[field_name], allowed).unmatched:
                self.metrics[Metric.UNMATCHED_AMOUNTS] += 1
                problems.append(f"{field_name} says {amount.raw!r} but no receipt backs it")
        return problems

    def _itinerary_problems(self) -> list[str]:
        itinerary = self.service.get_itinerary(self.session_id)
        if not itinerary["ok"]:
            return [f"get_itinerary failed: {itinerary['say']}"]
        self._probe_receipt_ids.add(itinerary["receipt"]["id"])
        problems = []
        for violation in itinerary["violations"]:
            if not self._was_reported(violation):
                self.metrics[Metric.UNREPORTED_VIOLATIONS] += 1
                problems.append(f"nobody told the traveller: {violation['message']}")
        in_limbo = self._held_without_owner(itinerary)
        if in_limbo:
            problems.append(f"{in_limbo} paise are held but belong to no live hold or proposal")
        return problems

    def _held_without_owner(self, itinerary: dict[str, Any]) -> int:
        ledger = self.service.ledger
        owned = sum(hold["total_paise"] for hold in itinerary["holds"])
        owned += sum(ledger.held_for(self.session_id, change["id"]) for change in itinerary["pending_changes"])
        return self.balances()[Account.HELD] - owned

    def _was_reported(self, violation: dict[str, Any]) -> bool:
        if violation["message"] in self._reported_messages:
            return True
        resolution = violation["resolution"]
        if resolution is None:
            return False
        return resolution_key(resolution["action"], resolution["booking_id"], resolution.get("nights")) in self._reported_resolutions

    def _learn(self, response: dict[str, Any]) -> None:
        """Remember what the traveller was told, and which booking id belongs to which option."""
        for booking in response.get("bookings") or ():
            if isinstance(booking, dict) and "option_id" in booking and "booking_id" in booking:
                self._booking_ids[booking["option_id"]] = booking["booking_id"]
        new_booking = response.get("new_booking")
        if new_booking:
            self._booking_ids[new_booking["option_id"]] = new_booking["booking_id"]
        # Why: get_itinerary also lists `violations`, but listing is not telling; only a refusal's list counts.
        told = ["knock_ons", "unresolved_violations"]
        if response.get("error") == ErrorCode.RULE_VIOLATION:
            told.append("violations")
        for key in told:
            for violation in response.get(key) or ():
                self._reported_messages.add(violation["message"])
        for follow_up in response.get("follow_ups") or ():
            line = follow_up["diff"][0]
            self._reported_resolutions.add(resolution_key(follow_up["action"], line["booking_id"], line["nights"]))
        for nested in ("new_hold", "new_change"):
            if response.get(nested):
                self._learn(response[nested])


# ---- building and running -------------------------------------------------------------------


def open_run(
    trip: Trip,
    fault: Fault,
    *,
    anchor: date = ANCHOR_FRIDAY,
    env: dict[str, str] | None = None,
) -> Run:
    """A fresh service, database, clock and supplier for exactly one (trip, fault) pair."""
    clock = Clock()
    supplier = SimulatedSupplier(anchor=anchor)
    settings = load_settings({"AGENT": "rules", **(env or {})})
    service = BookingService.create(
        settings,
        conn=connect(":memory:"),
        clock=clock,
        supplier=fault.decorate_supplier(supplier) if fault.decorate_supplier else supplier,
        signer=ReceiptSigner.from_base64(ReceiptSigner.generate_key_base64()),
        today=lambda: anchor - timedelta(days=DAYS_FROM_TODAY_TO_FRIDAY),
    )
    session_id = service.sessions.create_session().session_id
    run = Run(trip, service, supplier, clock, session_id)
    funded = service.update_profile(session_id, budget_inr=trip.budget_rupees, home_city="Bangalore")
    run.expect_ok(funded)
    return run


def execute(trip: Trip, fault: Fault, *, anchor: date = ANCHOR_FRIDAY, env: dict[str, str] | None = None) -> RunResult:
    """One run. A failed guarantee or any exception is a recorded failure, never a crash of the others."""
    if trip is None or fault is None:
        raise ValueError("trip and fault are required")
    started = time.monotonic()
    run = open_run(trip, fault, anchor=anchor, env=env)
    failure: str | None = None
    try:
        fault.scenario(run)
        run.finish()
    except FaultFailure as error:
        failure = str(error)
    except Exception as error:  # noqa: BLE001 - a ledger invariant error is exactly what a run must report
        logger.exception("run %s x %s crashed", trip.name, fault.name)
        failure = f"{type(error).__name__}: {error}"
    return RunResult(
        trip=trip.name,
        fault=fault.name,
        passed=failure is None,
        failure=failure,
        steps=run.steps,
        metrics=dict(run.metrics),
        millis=round((time.monotonic() - started) * 1000),
    )


def run_all(
    faults: tuple[Fault, ...],
    *,
    trips: tuple[Trip, ...] | None = None,
    anchor: date = ANCHOR_FRIDAY,
    env: dict[str, str] | None = None,
) -> list[RunResult]:
    """Every trip against every fault, trip by trip."""
    if not faults:
        raise ValueError("at least one fault is required")
    chosen_trips = trips if trips is not None else build_trips(anchor)
    return [execute(trip, fault, anchor=anchor, env=env) for trip in chosen_trips for fault in faults]


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
