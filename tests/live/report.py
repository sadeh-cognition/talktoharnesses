"""Per-gate step report: what each live gate verified, ran without proof, skipped, or failed.

Gates record every step here, and ``pytest_terminal_summary`` in the live
conftest prints the table under ``-q`` too, so a green run says which steps
it actually proved and a red one names every step that failed, not just the
first.
"""

from __future__ import annotations

import os
import re
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

StepStatus = Literal["verified", "unverified", "skipped", "failed"]

# A step's detail in the printed table; a failure's full text is in the raised group.
_DETAIL_LIMIT = 300


class MissingUsage(AssertionError):
    """A turn ended without a valid pre-terminal ``usage_updated``.

    Raised at the end of a gate, and only when no step failed, so a kind
    whose provider omits usage still exercises the rest of the gate; a known
    upstream gap marks its gate ``xfail(strict=True, raises=MissingUsage)``.
    """


class GateFailures(ExceptionGroup[Exception]):
    """One or more gate steps failed; the steps after them still ran.

    Each failure carries a note naming its step. Missing usage joins the
    group as a ``MissingUsage``, so an ``xfail(raises=MissingUsage)`` gate
    still fails when any step does.
    """


@dataclass(frozen=True)
class Step:
    name: str
    status: StepStatus
    detail: str = ""


# What a gate step that returned can show.
OutcomeStatus = Literal["verified", "unverified", "skipped"]


@dataclass(frozen=True)
class Outcome:
    """What a gate step that returned showed; ``GateSteps`` records it as the step's row."""

    status: OutcomeStatus
    detail: str = ""


@dataclass
class GateReport:
    gate: str
    steps: list[Step] = field(default_factory=list[Step])
    usage_failures: list[str] = field(default_factory=list[str])
    errors: list[Exception] = field(default_factory=list[Exception])

    def verified(self, name: str, detail: str = "") -> None:
        self.steps.append(Step(name, "verified", detail))

    def unverified(self, name: str, detail: str) -> None:
        self.steps.append(Step(name, "unverified", detail))

    def skipped(self, name: str, reason: str) -> None:
        self.steps.append(Step(name, "skipped", reason))

    def record(self, name: str, outcome: Outcome) -> None:
        self.steps.append(Step(name, outcome.status, outcome.detail))

    def failed(self, name: str, error: Exception) -> None:
        error.add_note(f"live gate step: {name}")
        self.errors.append(error)
        self.steps.append(Step(name, "failed", describe_failure(error)))

    def raise_for_failures(self) -> None:
        """Raise every failed step together, else ``MissingUsage`` for turns without usage."""
        usage = MissingUsage("; ".join(self.usage_failures)) if self.usage_failures else None
        if self.errors:
            failed = ", ".join(step.name for step in self.steps if step.status == "failed")
            errors = [*self.errors, *([usage] if usage is not None else [])]
            raise GateFailures(f"live gate steps failed: {failed}", errors)
        if usage is not None:
            raise usage


def describe_failure(error: BaseException) -> str:
    """The error, prefixed with the innermost live-test line that raised it."""
    live = Path(__file__).parent
    frames = [
        frame
        for frame in traceback.extract_tb(error.__traceback__)
        if Path(frame.filename).is_relative_to(live)
    ]
    where = f"{Path(frames[-1].filename).name}:{frames[-1].lineno}: " if frames else ""
    message = str(error)
    return f"{where}{type(error).__name__}" + (f": {message}" if message else "")


REPORTS: list[GateReport] = []


def start_report() -> GateReport:
    """A report named after the running test, registered for the run summary."""
    current = os.environ.get("PYTEST_CURRENT_TEST", "live-gate")
    report = GateReport(gate=current.rsplit(" ", 1)[0])
    REPORTS.append(report)
    return report


def _one_line(text: str) -> str:
    flat = re.sub(r"\s+", " ", text).strip()
    return flat if len(flat) <= _DETAIL_LIMIT else flat[: _DETAIL_LIMIT - 3] + "..."


def format_reports(reports: list[GateReport]) -> list[str]:
    lines: list[str] = []
    for report in reports:
        lines.append(report.gate)
        for step in report.steps:
            detail = f": {_one_line(step.detail)}" if step.detail else ""
            lines.append(f"  {step.status:<10} {step.name}{detail}")
        for failure in report.usage_failures:
            lines.append(f"  {'no usage':<10} {failure}")
    return lines
