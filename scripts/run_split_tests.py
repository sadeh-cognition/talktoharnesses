"""Run the ``tth-*`` split test suites concurrently.

Usage:
    uv run python scripts/run_split_tests.py
    uv run python scripts/run_split_tests.py --jobs 4 --split tth-claude --split tth-types
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

_SUMMARY = re.compile(r"(\d+) passed")
_FAILED = re.compile(r"(\d+) (?:failed|errors?)")
_SUMMARY_LINE = re.compile(r"^=*\s*\d+ \w+.* in [\d.]+s")


@dataclass(frozen=True)
class SuiteResult:
    name: str
    returncode: int
    wall: float
    summary: str
    tests: str
    output: str


def discover_splits(root: Path = ROOT) -> dict[str, Path]:
    return {split.name: split for split in sorted(root.glob("tth-*")) if (split / "tests").is_dir()}


def run_suite(name: str, cwd: Path, command: list[str]) -> SuiteResult:
    env = {key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"}
    started = time.perf_counter()
    result = subprocess.run(command, cwd=cwd, capture_output=True, text=True, env=env)
    wall = time.perf_counter() - started
    output = (result.stdout + result.stderr).strip()
    lines = output.splitlines()
    summaries = [line for line in lines if _SUMMARY_LINE.match(line)]
    summary = summaries[-1] if summaries else (lines[-1] if lines else "")
    passed = _SUMMARY.search(summary)
    failed = _FAILED.search(summary)
    tests = passed.group(1) if passed else "?"
    if failed:
        tests += f" ({failed.group(0)})"
    return SuiteResult(
        name=name,
        returncode=result.returncode,
        wall=wall,
        summary=summary,
        tests=tests,
        output=output,
    )


def run_suites(
    suites: Sequence[tuple[str, Path, list[str]]],
    *,
    jobs: int,
) -> list[SuiteResult]:
    if jobs < 1:
        raise ValueError(f"jobs must be >= 1, got {jobs}")
    if jobs == 1 or len(suites) <= 1:
        return [run_suite(name, cwd, command) for name, cwd, command in suites]
    with ThreadPoolExecutor(max_workers=min(len(suites), jobs)) as pool:
        futures = [pool.submit(run_suite, name, cwd, command) for name, cwd, command in suites]
        return [future.result() for future in futures]


DEFAULT_JOBS = "4"


def positive_jobs(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid integer: {raw!r}") from exc
    if value < 1:
        raise argparse.ArgumentTypeError(f"--jobs must be >= 1, got {value}")
    return value


def main(argv: list[str] | None = None) -> int:
    splits = discover_splits()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--split",
        action="append",
        choices=sorted(splits),
        help="run only the named split(s); default: all",
    )
    parser.add_argument(
        "--jobs",
        type=positive_jobs,
        default=os.environ.get("TTH_SPLIT_JOBS", DEFAULT_JOBS),
        help="maximum number of split suites to run concurrently (default: 4)",
    )
    args, extra_args = parser.parse_known_args(argv)
    names = args.split or list(splits)
    command = ["uv", "run", "pytest", "-q", "--tb=short", *extra_args]
    started = time.perf_counter()

    results = run_suites([(name, splits[name], command) for name in names], jobs=args.jobs)

    failed = 0
    for result in results:
        status = "PASS" if result.returncode == 0 else "FAIL"
        print(f"[{status}] {result.name:16} {result.wall:5.1f}s  {result.summary}")
        if result.returncode != 0:
            failed += 1
            sys.stderr.write(
                f"\n--- {result.name} (exit {result.returncode}) ---\n{result.output}\n"
            )

    total = time.perf_counter() - started
    print(f"Ran {len(results)} split suites in {total:.1f}s wall ({failed} failed)")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
