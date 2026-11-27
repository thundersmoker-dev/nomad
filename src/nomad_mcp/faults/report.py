"""Turn run results into reports/fault_replays.md and .json, and the command-line entry point."""

from __future__ import annotations

import argparse
import json
import logging
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from nomad_mcp.faults.faults import FAULTS
from nomad_mcp.faults.harness import ANCHOR_FRIDAY, Metric, RunResult, run_all
from nomad_mcp.faults.scripts import build_trips

DEFAULT_REPORT_DIR = "reports"
REPORT_STEM = "fault_replays"
PASS_MARK, FAIL_MARK = "pass", "FAIL"
MARKDOWN_PIPE = "\\|"
EXPECTED_NOISE = ("nomad_mcp.booking", "nomad_mcp.voice.shell")

# What each metric means, in the words of the submitted abstract.
_METRIC_MEANINGS = {
    Metric.DRIFT_PAISE: "Worst gap between the six accounts and the budget, in paise (target 0)",
    Metric.DUPLICATE_BOOKINGS: "Options booked more than once at the supplier (target 0)",
    Metric.UNREPORTED_VIOLATIONS: "Itinerary rule violations nobody told the traveller about (target 0)",
    Metric.UNMATCHED_AMOUNTS: "Rupee figures spoken or shown that no signed receipt backs (target 0)",
}


def summarize(results: Sequence[RunResult]) -> dict[str, Any]:
    if not results:
        raise ValueError("there are no results to summarise")
    passed = sum(1 for result in results if result.passed)
    drift = max(result.metrics[Metric.DRIFT_PAISE] for result in results)
    metrics = {Metric.DRIFT_PAISE: drift}
    for metric in (Metric.DUPLICATE_BOOKINGS, Metric.UNREPORTED_VIOLATIONS, Metric.UNMATCHED_AMOUNTS):
        metrics[metric] = sum(result.metrics[metric] for result in results)
    return {"runs": len(results), "passed": passed, "failed": len(results) - passed, "metrics": metrics}


def render_json(results: Sequence[RunResult], generated_at: str) -> str:
    document = {
        "generated_at": generated_at,
        "anchor_friday": ANCHOR_FRIDAY.isoformat(),
        "summary": summarize(results),
        "faults": {fault.name: fault.guarantee for fault in FAULTS},
        "trips": {trip.name: trip.title for trip in build_trips(ANCHOR_FRIDAY)},
        "runs": [
            {
                "trip": result.trip,
                "fault": result.fault,
                "passed": result.passed,
                "failure": result.failure,
                "millis": result.millis,
                "metrics": result.metrics,
                "steps": [
                    {"label": step.label, "outcome": step.outcome, "balances_rupees": step.balances_rupees}
                    for step in result.steps
                ],
            }
            for result in results
        ],
    }
    return json.dumps(document, indent=2, ensure_ascii=False) + "\n"


def render_markdown(results: Sequence[RunResult], generated_at: str) -> str:
    summary = summarize(results)
    lines = [
        "# Fault replays",
        "",
        f"Generated {generated_at}. Anchor Friday {ANCHOR_FRIDAY.isoformat()}, simulated supplier, no language model.",
        "",
        f"**{summary['passed']} of {summary['runs']} runs passed** ({summary['failed']} failed).",
        "",
        "## Metrics",
        "",
        "| Metric | Value | Meaning |",
        "|---|---|---|",
        *(f"| {metric} | {summary['metrics'][metric]} | {meaning} |" for metric, meaning in _METRIC_MEANINGS.items()),
        "",
        *_matrix(results),
        "",
        "## What each fault guarantees",
        "",
        "| Fault | Guarantee |",
        "|---|---|",
        *(f"| {fault.name} | {fault.guarantee} |" for fault in FAULTS),
        "",
        "## Trips",
        "",
        "| Trip | Description |",
        "|---|---|",
        *(f"| {trip.name} | {trip.title} (budget {trip.budget_rupees:,} rupees) |" for trip in build_trips(ANCHOR_FRIDAY)),
        "",
        *_failures(results),
    ]
    return "\n".join(lines) + "\n"


def write_reports(results: Sequence[RunResult], out_dir: Path) -> tuple[Path, Path]:
    generated_at = datetime.now(UTC).isoformat(timespec="seconds")
    out_dir.mkdir(parents=True, exist_ok=True)
    markdown = out_dir / f"{REPORT_STEM}.md"
    json_path = out_dir / f"{REPORT_STEM}.json"
    markdown.write_text(render_markdown(results, generated_at), encoding="utf-8")
    json_path.write_text(render_json(results, generated_at), encoding="utf-8")
    return markdown, json_path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nomad_mcp.faults", description=__doc__)
    parser.add_argument("--out", default=DEFAULT_REPORT_DIR, help="directory for the reports (default: ./reports)")
    arguments = parser.parse_args(argv)

    logging.basicConfig(level=logging.ERROR, format="%(levelname)s %(name)s: %(message)s")
    with _expected_warnings_silenced():
        results = run_all(FAULTS)
    markdown, json_path = write_reports(results, Path(arguments.out))

    summary = summarize(results)
    for result in results:
        if not result.passed:
            print(f"FAIL {result.trip} x {result.fault}: {result.failure}")
    print(f"{summary['passed']} of {summary['runs']} fault replays passed. Metrics: {summary['metrics']}")
    print(f"Reports: {markdown} and {json_path}")
    return 0 if summary["failed"] == 0 else 1


@contextmanager
def _expected_warnings_silenced() -> Iterator[None]:
    """The faults break the supplier on purpose, so the service's warnings are the expected path;
    a run that really breaks is reported in the results instead."""
    loggers = [logging.getLogger(name) for name in EXPECTED_NOISE]
    previous = [logger.level for logger in loggers]
    for logger in loggers:
        logger.setLevel(logging.CRITICAL)
    try:
        yield
    finally:
        for logger, level in zip(loggers, previous):
            logger.setLevel(level)


def _matrix(results: Sequence[RunResult]) -> list[str]:
    by_pair = {(result.trip, result.fault): result for result in results}
    trips = list(dict.fromkeys(result.trip for result in results))
    faults = list(dict.fromkeys(result.fault for result in results))
    lines = ["## Results", "", "| Trip | " + " | ".join(faults) + " |", "|---|" + "---|" * len(faults)]
    for trip in trips:
        cells = [PASS_MARK if by_pair[(trip, fault)].passed else FAIL_MARK for fault in faults]
        lines.append(f"| {trip} | " + " | ".join(cells) + " |")
    return lines


def _failures(results: Sequence[RunResult]) -> list[str]:
    failed = [result for result in results if not result.passed]
    if not failed:
        return ["## Failures", "", "None."]
    lines = ["## Failures", ""]
    for result in failed:
        message = (result.failure or "").replace("|", MARKDOWN_PIPE)
        lines += [f"### {result.trip} x {result.fault}", "", message, "", "| Step | Outcome |", "|---|---|"]
        lines += [f"| {step.label.replace('|', MARKDOWN_PIPE)} | {step.outcome} |" for step in result.steps]
        lines.append("")
    return lines
