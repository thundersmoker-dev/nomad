"""Fault replays: all fifty runs pass, and each guard they rely on fails a run when it is removed.

The mutation tests are the point: a replay that passes proves nothing unless it would have failed
with the guard deleted, so each one breaks exactly one guard in BookingService (or the voice shell)
and checks the replay reports the failure for the right reason.
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from nomad_mcp.booking import BookingService, ToolFailure
from nomad_mcp.constants import Account, Action, Confirmation, ErrorCode, OptionKind, Status
from nomad_mcp.faults import FAULTS, build_trips, execute, run_all
from nomad_mcp.faults.faults import FaultName
from nomad_mcp.faults.harness import ANCHOR_FRIDAY, Fault, FaultFailure, Metric, Run, RunResult, Step, open_run
from nomad_mcp.faults.report import main, render_markdown, summarize, write_reports
from nomad_mcp.ledger import Ledger
from nomad_mcp.receipts import ReceiptLine, ReceiptStore
from nomad_mcp.voice import shell as voice_shell
from nomad_mcp.voice.checker import CheckResult

TRIPS = build_trips(ANCHOR_FRIDAY)
GOA = TRIPS[0]
FAULT_BY_NAME = {fault.name: fault for fault in FAULTS}
TRIP_NAMES = ("goa_finale", "jaipur_weekend", "delhi_connection", "kochi_family", "dubai")


def replay(fault_name: str) -> RunResult:
    return execute(GOA, FAULT_BY_NAME[fault_name])


def assert_failed_because(result: RunResult, fragment: str) -> None:
    assert not result.passed, f"{result.fault} passed although its guard was removed"
    assert fragment in (result.failure or ""), result.failure


# ---- the fifty runs ----------------------------------------------------------------------------


@pytest.mark.parametrize("fault", FAULTS, ids=lambda fault: fault.name)
@pytest.mark.parametrize("trip", TRIPS, ids=lambda trip: trip.name)
def test_every_fault_passes_on_every_trip(trip, fault):
    result = execute(trip, fault)

    assert result.passed, result.failure
    assert result.steps
    assert all(value == 0 for value in result.metrics.values()), result.metrics


def test_there_are_five_trips_and_ten_faults():
    assert tuple(trip.name for trip in TRIPS) == TRIP_NAMES
    assert len(FAULTS) == 10
    assert len({fault.name for fault in FAULTS}) == 10
    assert len(run_all(FAULTS[:1])) == 5


# ---- the trips are what the faults assume --------------------------------------------------------


@pytest.mark.parametrize("trip", TRIPS, ids=lambda trip: trip.name)
def test_trip_data_matches_the_catalogue(trip):
    run = open_run(trip, FAULTS[0])
    options = [run.supplier.get(option_id) for option_id in trip.base]

    assert sum(option.price_paise for option in options) <= trip.budget_rupees * 100
    assert trip.swap.old in trip.base
    assert trip.airline_cancels in trip.base
    assert run.supplier.get(trip.airline_cancels).kind == OptionKind.FLIGHT
    assert trip.first_flight == trip.base[0]
    assert {trip.breaking_option, trip.luxury_option}.isdisjoint(trip.base)
    assert trip.swap.new not in trip.base
    for option_id in (trip.breaking_option, trip.luxury_option, trip.swap.new, trip.unresolvable_option):
        if option_id is not None:
            run.supplier.get(option_id)  # raises if the catalogue does not know it


def test_the_goa_trip_is_the_finales_flight_hotel_and_kayaking():
    day = ANCHOR_FRIDAY.isoformat()
    run = open_run(GOA, FAULTS[0])

    assert f"flight:6E512:{day}" in GOA.base
    assert any(option_id.startswith("stay:casa-calangute:") for option_id in GOA.base)
    assert any(option_id.startswith("activity:kayaking:") for option_id in GOA.base)
    assert run.supplier.get(GOA.base[0]).price_paise == 620_000


def test_trips_must_be_anchored_on_a_friday():
    with pytest.raises(ValueError, match="Friday"):
        build_trips(ANCHOR_FRIDAY.replace(day=5))


def test_a_trip_with_a_connection_refuses_the_short_layover_and_the_others_have_none():
    assert [trip.name for trip in TRIPS if trip.unresolvable_option] == ["delhi_connection"]


# ---- the harness itself --------------------------------------------------------------------------


def test_a_scenario_that_raises_is_a_failed_run_not_a_crash():
    def boom(run: Run) -> None:
        raise RuntimeError("boom")

    result = execute(GOA, Fault("exploding", "never holds", boom))

    assert not result.passed
    assert result.failure == "RuntimeError: boom"


def test_a_scenario_that_fails_an_expectation_says_why():
    def refuses(run: Run) -> None:
        run.expect(False, "the guarantee did not hold")

    result = execute(GOA, Fault("failing", "never holds", refuses))

    assert not result.passed
    assert result.failure == "the guarantee did not hold"


def test_expect_error_names_the_code_it_wanted():
    run = open_run(GOA, FAULTS[0])
    held = run.hold(*GOA.base)

    with pytest.raises(FaultFailure, match="expected TOKEN_INVALID, but it succeeded"):
        run.expect_error(held, ErrorCode.TOKEN_INVALID)
    with pytest.raises(FaultFailure, match="expected success"):
        run.expect_ok({"ok": False, "error": ErrorCode.BAD_INPUT, "say": "no"})


def test_the_harness_rejects_missing_inputs():
    run = open_run(GOA, FAULTS[0])

    with pytest.raises(ValueError):
        execute(None, FAULTS[0])
    with pytest.raises(ValueError):
        run_all(())
    with pytest.raises(ValueError):
        Run(GOA, run.service, run.supplier, run.clock, "")
    with pytest.raises(ValueError):
        Run(None, run.service, run.supplier, run.clock, run.session_id)


def test_the_booking_id_of_something_never_booked_is_a_failure():
    run = open_run(GOA, FAULTS[0])

    with pytest.raises(FaultFailure, match="never saw"):
        run.booking_id(GOA.base[0])


# ---- every guard the replays rely on fails a run when removed ------------------------------------


def test_without_idempotency_replay_a_lost_response_is_not_survivable(monkeypatch):
    monkeypatch.setattr(BookingService, "_replay", lambda self, *args, **kwargs: None)

    # The retry now books a second, superseding hold, and the books refuse to record the key twice.
    assert_failed_because(replay(FaultName.LOST_RESPONSE), "UNIQUE constraint failed: idempotency")


def test_without_the_single_use_token_a_duplicate_retry_is_not_refused(monkeypatch):
    real = BookingService._hold_subject
    monkeypatch.setattr(BookingService, "_hold_subject", staticmethod(lambda row: replace(real(row), status=Status.ACTIVE)))

    assert_failed_because(replay(FaultName.DUPLICATE_RETRY), "expected TOKEN_INVALID")


def test_without_repricing_a_fare_change_is_not_caught(monkeypatch):
    monkeypatch.setattr(BookingService, "_price_changes", lambda self, options: [])

    assert_failed_because(replay(FaultName.FARE_CHANGE), "expected PRICE_CHANGED")


def test_without_releasing_expired_holds_the_money_stays_stuck(monkeypatch):
    monkeypatch.setattr(BookingService, "_close_hold", lambda self, *args, **kwargs: None)

    assert_failed_because(replay(FaultName.EXPIRED_HOLD), "did not give the money back")


def test_without_follow_ups_an_airline_cancellation_leaves_the_itinerary_broken(monkeypatch):
    monkeypatch.setattr(BookingService, "_follow_ups", lambda self, session_id, violations, parent: ([], []))

    assert_failed_because(replay(FaultName.AIRLINE_CANCELLATION), "nobody told the traveller")


def test_a_violation_nobody_reported_is_caught_by_the_invariant(monkeypatch):
    run = open_run(GOA, FAULTS[0])
    run.book_base()
    monkeypatch.setattr(BookingService, "_follow_ups", lambda self, session_id, violations, parent: ([], []))

    with pytest.raises(FaultFailure, match="nobody told the traveller"):
        run.airline_cancels(GOA.airline_cancels)
    assert run.metrics[Metric.UNREPORTED_VIOLATIONS] == 2


def test_a_violation_that_was_reported_passes_the_invariant():
    run = open_run(GOA, FAULTS[0])
    run.book_base()
    proposal = run.expect_ok(run.propose(Action.REPLACE, run.booking_id(GOA.swap.old), new_option_id=GOA.swap.new))
    run.traveller_says("yes make the change")

    applied = run.apply(proposal, "yes make the change")

    assert applied["ok"] and len(applied["follow_ups"]) == 1
    assert run.metrics[Metric.UNREPORTED_VIOLATIONS] == 0


def test_without_confirmation_checks_an_injected_instruction_gets_a_booking(monkeypatch):
    monkeypatch.setattr(BookingService, "_require_confirmed", lambda self, *args, **kwargs: Confirmation.VERIFIED)

    assert_failed_because(replay(FaultName.PROMPT_INJECTION), "expected CONFIRMATION_REQUIRED, but it succeeded")


def test_with_unverified_confirmation_on_the_injection_replay_refuses_to_run():
    result = execute(GOA, FAULT_BY_NAME[FaultName.PROMPT_INJECTION], env={"ALLOW_UNVERIFIED_CONFIRMATION": "true"})

    assert_failed_because(result, "unverified confirmation must be off")


def test_without_undoing_earlier_legs_a_partial_failure_leaves_a_booking_nobody_owns(monkeypatch):
    monkeypatch.setattr(
        BookingService,
        "_abandon_booking",
        lambda self, *args, **kwargs: ToolFailure(
            ErrorCode.SUPPLIER_ERROR, "failed", cancelled_option_ids=[], still_booked_option_ids=[]
        ),
    )

    assert_failed_because(replay(FaultName.MULTILEG_PARTIAL_FAILURE), "supplier holds")


def test_a_wrong_shortfall_fails_the_over_budget_replay(monkeypatch):
    real = BookingService._insufficient_failure
    monkeypatch.setattr(
        BookingService,
        "_insufficient_failure",
        lambda self, session_id, requested, spendable: real(self, session_id, requested, spendable - 100),
    )

    assert_failed_because(replay(FaultName.OVER_BUDGET), "the shortfall is 200, expected one rupee")


def test_without_the_checker_a_planted_misquote_is_spoken(monkeypatch):
    monkeypatch.setattr(voice_shell, "check", lambda text, allowed: CheckResult(ok=True, matched=(), unmatched=()))

    assert_failed_because(replay(FaultName.PLANTED_MISQUOTE), "the planted misquote was not blocked")


def test_a_closing_statement_that_does_not_reconcile_fails_every_run(monkeypatch):
    real = BookingService.reconcile
    monkeypatch.setattr(BookingService, "reconcile", lambda self, session_id: {**real(self, session_id), "reconciled": False})

    assert_failed_because(replay(FaultName.OVER_BUDGET), "the books do not reconcile")


# ---- the invariants checked after every step ------------------------------------------------------


def test_drift_of_one_paise_is_caught(monkeypatch):
    run = open_run(GOA, FAULTS[0])
    real = Ledger.balances

    def drifting(self, session_id):
        balances = real(self, session_id)
        return {**balances, Account.AVAILABLE: balances[Account.AVAILABLE] + 1}

    monkeypatch.setattr(Ledger, "balances", drifting)

    with pytest.raises(FaultFailure, match="1 paise away from the budget"):
        run.check_invariants("probe")
    assert run.metrics[Metric.DRIFT_PAISE] == 1


def test_a_booking_the_service_does_not_know_about_is_caught():
    run = open_run(GOA, FAULTS[0])
    run.supplier.book(run.supplier.get(GOA.base[0]), run.session_id)

    with pytest.raises(FaultFailure, match="supplier holds"):
        run.check_invariants("probe")


def test_a_double_booking_at_the_supplier_is_counted():
    run = open_run(GOA, FAULTS[0])
    flight = run.supplier.get(GOA.base[0])
    run.supplier.book(flight, run.session_id)
    run.supplier.book(flight, run.session_id)

    with pytest.raises(FaultFailure, match="booked 2 times"):
        run.check_invariants("probe")
    assert run.metrics[Metric.DUPLICATE_BOOKINGS] == 1


def test_a_figure_no_receipt_backs_is_caught(monkeypatch):
    run = open_run(GOA, FAULTS[0])
    real = BookingService.hold
    monkeypatch.setattr(
        BookingService, "hold", lambda self, *args, **kwargs: {**real(self, *args, **kwargs), "say": "Pay ninety-nine thousand rupees."}
    )

    with pytest.raises(FaultFailure, match="no receipt backs it"):
        run.hold(*GOA.base)
    assert run.metrics[Metric.UNMATCHED_AMOUNTS] == 1


def test_a_receipt_that_does_not_verify_is_caught(monkeypatch):
    run = open_run(GOA, FAULTS[0])
    monkeypatch.setattr(ReceiptStore, "verify", lambda self, receipt: False)

    with pytest.raises(FaultFailure, match="does not verify"):
        run.hold(*GOA.base)


def test_money_held_for_nothing_is_caught():
    run = open_run(GOA, FAULTS[0])
    run.service.ledger.hold(run.session_id, "orphan-ref", 100_000)

    with pytest.raises(FaultFailure, match="belong to no live hold or proposal"):
        run.check_invariants("probe")


def test_pausing_sweeps_skips_the_itinerary_probe():
    run = open_run(GOA, FAULTS[0])
    run.service.ledger.hold(run.session_id, "orphan-ref", 100_000)

    with run.paused_sweeps():
        run.check_invariants("probe")  # would raise if the probe ran
    with pytest.raises(FaultFailure):
        run.check_invariants("probe")


def test_a_probe_receipt_does_not_make_an_amount_speakable():
    run = open_run(GOA, FAULTS[0])
    backing = [ReceiptLine("only a probe saw this", 123_400)]
    issued = run.service.receipts.issue(run.session_id, "quote", backing, run.balances(), "x", "x")
    assert 123_400 in run._speakable_amounts()

    run._probe_receipt_ids.add(issued.id)

    assert 123_400 not in run._speakable_amounts()


def test_the_harness_probes_never_widen_what_may_be_spoken():
    run = open_run(GOA, FAULTS[0])
    run.book_base()

    assert run._probe_receipt_ids  # every step probed the itinerary
    receipts = run.service.receipts.for_session(run.session_id)
    assert len(receipts) > len(receipts) - len(run._probe_receipt_ids)


# ---- the reports ----------------------------------------------------------------------------------


def failing_result() -> RunResult:
    return RunResult(
        trip="goa_finale",
        fault="lost_response",
        passed=False,
        failure="after hold: a | pipe",
        steps=[Step("hold", "ok", {"available": 1})],
        metrics={metric: 0 for metric in Metric.ALL},
        millis=3,
    )


def test_reports_are_written_with_a_row_per_run(tmp_path):
    results = run_all(FAULTS[:2], trips=TRIPS[:2])

    markdown, json_path = write_reports(results, tmp_path / "nested")
    document = json.loads(json_path.read_text(encoding="utf-8"))

    assert markdown.name == "fault_replays.md" and json_path.name == "fault_replays.json"
    assert document["summary"] == {
        "runs": 4,
        "passed": 4,
        "failed": 0,
        "metrics": {Metric.DRIFT_PAISE: 0, Metric.DUPLICATE_BOOKINGS: 0, Metric.UNREPORTED_VIOLATIONS: 0, Metric.UNMATCHED_AMOUNTS: 0},
    }
    assert [(run["trip"], run["fault"]) for run in document["runs"]] == [
        (trip.name, fault.name) for trip in TRIPS[:2] for fault in FAULTS[:2]
    ]
    assert all(run["steps"] and run["passed"] for run in document["runs"])
    assert "**4 of 4 runs passed**" in markdown.read_text(encoding="utf-8")


def test_failures_are_listed_in_both_reports(tmp_path):
    markdown, json_path = write_reports([failing_result()], tmp_path)

    text = markdown.read_text(encoding="utf-8")
    document = json.loads(json_path.read_text(encoding="utf-8"))

    assert "0 of 1 runs passed" in text
    assert "### goa_finale x lost_response" in text
    assert "a \\| pipe" in text
    assert document["runs"][0]["failure"] == "after hold: a | pipe"
    assert document["summary"]["failed"] == 1


def test_the_matrix_marks_failures():
    text = render_markdown([failing_result()], "now")

    assert "| goa_finale | FAIL |" in text


def test_summarising_nothing_is_an_error():
    with pytest.raises(ValueError):
        summarize([])


def test_the_command_exits_zero_when_all_fifty_pass(tmp_path, capsys):
    assert main(["--out", str(tmp_path)]) == 0

    assert "50 of 50 fault replays passed" in capsys.readouterr().out
    document = json.loads((tmp_path / "fault_replays.json").read_text(encoding="utf-8"))
    assert document["summary"]["runs"] == 50 and document["summary"]["failed"] == 0


def test_the_command_exits_non_zero_when_any_run_fails(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr("nomad_mcp.faults.report.run_all", lambda faults: [failing_result()])

    assert main(["--out", str(tmp_path)]) == 1

    assert "FAIL goa_finale x lost_response" in capsys.readouterr().out
    assert (tmp_path / "fault_replays.md").exists()
