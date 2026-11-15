"""Time the non-live test suites and append the results to docs/test-run-times.md.

The log is append-only: this script only ever adds rows to its end, and earlier
rows are never edited or removed. Run from anywhere:

    uv run python scripts/record_test_times.py --note "what changed"
    uv run python scripts/record_test_times.py --suite root --note "..."

Each row is one suite run: the root suite exactly as the coverage gate runs it
(scripts/ci/common.sh ``ci_coverage``), or one split's ``uv run pytest -q``.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOG = ROOT / "docs" / "test-run-times.md"

ROOT_COMMAND = [
    "uv",
    "run",
    "pytest",
    "-n",
    "auto",
    "--maxprocesses=4",
    "--dist=worksteal",
    "--ignore=tests/live",
    "--ignore=tests/performance",
    "--cov=talktoharnesses",
    "-q",
    "--tb=short",
    "-p",
    "no:cacheprovider",
]
SPLIT_COMMAND = ["uv", "run", "pytest", "-q", "--tb=short", "-p", "no:cacheprovider"]

_SUMMARY = re.compile(r"(\d+) passed")
_FAILED = re.compile(r"(\d+) (?:failed|errors?)")
_SUMMARY_LINE = re.compile(r"^=*\s*\d+ \w+.* in [\d.]+s")


def _suites() -> dict[str, tuple[Path, list[str]]]:
    suites: dict[str, tuple[Path, list[str]]] = {"root": (ROOT, ROOT_COMMAND)}
    for split in sorted(ROOT.glob("tth-*")):
        if (split / "tests").is_dir():
            suites[split.name] = (split, SPLIT_COMMAND)
    return suites


def _commit() -> str:
    head = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True
    ).stdout.strip()
    dirty = subprocess.run(
        ["git", "status", "--porcelain"], cwd=ROOT, capture_output=True, text=True
    ).stdout.strip()
    return f"{head}+dirty" if dirty else head


def _run(name: str, cwd: Path, command: list[str]) -> tuple[float, str]:
    env = {key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"}
    started = time.perf_counter()
    result = subprocess.run(command, cwd=cwd, capture_output=True, text=True, env=env)
    wall = time.perf_counter() - started
    tail = (result.stdout + result.stderr).strip().splitlines()
    summaries = [line for line in tail if _SUMMARY_LINE.match(line)]
    summary = summaries[-1] if summaries else ""
    passed = _SUMMARY.search(summary)
    failed = _FAILED.search(summary)
    if result.returncode != 0:
        sys.stderr.write(f"{name} failed (exit {result.returncode}):\n" + "\n".join(tail[-30:]))
        sys.stderr.write("\n")
    tests = passed.group(1) if passed else "?"
    if failed:
        tests += f" ({failed.group(0)})"
    return wall, tests


def _append(rows: list[str]) -> None:
    with LOG.open("a", encoding="utf-8") as log:
        for row in rows:
            log.write(row + "\n")


def main() -> int:
    suites = _suites()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--suite", action="append", choices=sorted(suites), help="default: all")
    parser.add_argument("--note", default="", help="what this run measures")
    args = parser.parse_args()
    names = args.suite or list(suites)
    stamp = datetime.now(UTC).strftime("%Y-%m-%d %H:%M")
    commit = _commit()
    note = args.note.replace("|", "/")
    rows: list[str] = []
    total = 0.0
    for name in names:
        cwd, command = suites[name]
        wall, tests = _run(name, cwd, command)
        total += wall
        print(f"{name:18} {wall:7.1f}s  {tests}")
        rows.append(f"| {stamp} | {commit} | {name} | {tests} | {wall:.1f} | {note} |")
    if len(names) > 1:
        print(f"{'total (serial)':18} {total:7.1f}s")
        rows.append(f"| {stamp} | {commit} | total (serial) | | {total:.1f} | {note} |")
    _append(rows)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
