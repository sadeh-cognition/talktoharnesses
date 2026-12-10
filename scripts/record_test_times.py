"""Time the non-live test suites and append the results to docs/test-run-times.md.

The log is append-only: this script only ever adds rows to its end, and earlier
rows are never edited or removed. Run from anywhere:

    uv run python scripts/record_test_times.py --note "what changed"
    uv run python scripts/record_test_times.py --suite root --note "..."
    uv run python scripts/record_test_times.py --serial --note "..."

Each row is one suite run: the root suite as the coverage gate runs it
(scripts/ci/common.sh ``ci_coverage``), or one split's ``uv run pytest -q``.
By default the split suites run concurrently after ``root``; pass ``--serial``
to run every suite one after another.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run_split_tests import (  # noqa: E402
    DEFAULT_JOBS,
    ROOT,
    SuiteResult,
    discover_splits,
    positive_jobs,
    run_suite,
    run_suites,
)

LOG = ROOT / "docs" / "test-run-times.md"

ROOT_COMMAND = [
    "bash",
    str(ROOT / "scripts" / "ci" / "run.sh"),
    "coverage",
    "-p",
    "no:cacheprovider",
]
SPLIT_COMMAND = ["uv", "run", "pytest", "-q", "--tb=short", "-p", "no:cacheprovider"]


def _suites() -> dict[str, tuple[Path, list[str]]]:
    suites: dict[str, tuple[Path, list[str]]] = {"root": (ROOT, ROOT_COMMAND)}
    for name, cwd in discover_splits(ROOT).items():
        suites[name] = (cwd, SPLIT_COMMAND)
    return suites


def _commit() -> str:
    head = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True
    ).stdout.strip()
    dirty = subprocess.run(
        ["git", "status", "--porcelain"], cwd=ROOT, capture_output=True, text=True
    ).stdout.strip()
    return f"{head}+dirty" if dirty else head


def _report_failure(result: SuiteResult) -> None:
    if result.returncode != 0:
        tail = result.output.splitlines()[-30:]
        sys.stderr.write(f"{result.name} failed (exit {result.returncode}):\n" + "\n".join(tail))
        sys.stderr.write("\n")


def _append(rows: list[str]) -> None:
    with LOG.open("a", encoding="utf-8") as log:
        for row in rows:
            log.write(row + "\n")


def main() -> int:
    suites = _suites()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--suite", action="append", choices=sorted(suites), help="default: all")
    parser.add_argument("--note", default="", help="what this run measures")
    parser.add_argument(
        "--serial",
        action="store_true",
        help="run split suites serially instead of concurrently",
    )
    parser.add_argument(
        "--jobs",
        type=positive_jobs,
        default=os.environ.get("TTH_SPLIT_JOBS", DEFAULT_JOBS),
        help="maximum number of split suites to run concurrently (default: 4)",
    )
    args = parser.parse_args()
    names = args.suite or list(suites)
    stamp = datetime.now(UTC).strftime("%Y-%m-%d %H:%M")
    commit = _commit()
    note = args.note.replace("|", "/")
    rows: list[str] = []
    started = time.perf_counter()
    results: dict[str, SuiteResult] = {}

    if "root" in names:
        cwd, command = suites["root"]
        results["root"] = run_suite("root", cwd, command)
    split_specs = [(name, *suites[name]) for name in names if name != "root"]
    if split_specs:
        for result in run_suites(split_specs, jobs=1 if args.serial else args.jobs):
            results[result.name] = result

    wall_total = time.perf_counter() - started
    serial_total = 0.0
    for name in names:
        result = results[name]
        _report_failure(result)
        serial_total += result.wall
        print(f"{name:18} {result.wall:7.1f}s  {result.tests}")
        rows.append(
            f"| {stamp} | {commit} | {name} | {result.tests} | {result.wall:.1f} | {note} |"
        )
    if len(names) > 1:
        if args.serial:
            print(f"{'total (serial)':18} {serial_total:7.1f}s")
            rows.append(f"| {stamp} | {commit} | total (serial) | | {serial_total:.1f} | {note} |")
        else:
            print(f"{'total (parallel)':18} {wall_total:7.1f}s")
            rows.append(f"| {stamp} | {commit} | total (parallel) | | {wall_total:.1f} | {note} |")
    _append(rows)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
