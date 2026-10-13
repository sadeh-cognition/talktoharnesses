"""Per-gate step report: what each live gate verified, ran without proof, or skipped.

Gates record every step here, and ``pytest_terminal_summary`` in the live
conftest prints the table under ``-q`` too, so a green run says which steps
it actually proved.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Literal

StepStatus = Literal["verified", "unverified", "skipped"]


class MissingUsage(AssertionError):
    """A turn ended without a valid pre-terminal ``usage_updated``.

    Raised once at the end of a gate, after every other step ran, so a kind
    whose provider omits usage still exercises the rest of the gate; a known
    upstream gap marks its gate ``xfail(strict=True, raises=MissingUsage)``.
    """


@dataclass(frozen=True)
class Step:
    name: str
    status: StepStatus
    detail: str = ""


@dataclass
class GateReport:
    gate: str
    steps: list[Step] = field(default_factory=list[Step])
    usage_failures: list[str] = field(default_factory=list[str])

    def verified(self, name: str, detail: str = "") -> None:
        self.steps.append(Step(name, "verified", detail))

    def unverified(self, name: str, detail: str) -> None:
        self.steps.append(Step(name, "unverified", detail))

    def skipped(self, name: str, reason: str) -> None:
        self.steps.append(Step(name, "skipped", reason))

    def raise_missing_usage(self) -> None:
        if self.usage_failures:
            raise MissingUsage("; ".join(self.usage_failures))


REPORTS: list[GateReport] = []


def start_report() -> GateReport:
    """A report named after the running test, registered for the run summary."""
    current = os.environ.get("PYTEST_CURRENT_TEST", "live-gate")
    report = GateReport(gate=current.rsplit(" ", 1)[0])
    REPORTS.append(report)
    return report


def format_reports(reports: list[GateReport]) -> list[str]:
    lines: list[str] = []
    for report in reports:
        lines.append(report.gate)
        for step in report.steps:
            detail = f": {step.detail}" if step.detail else ""
            lines.append(f"  {step.status:<10} {step.name}{detail}")
        for failure in report.usage_failures:
            lines.append(f"  {'no usage':<10} {failure}")
    return lines
