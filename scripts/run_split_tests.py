"""Run the ``tth-*`` split test suites concurrently.

Usage:
    uv run python scripts/run_split_tests.py
    uv run python scripts/run_split_tests.py --jobs 4 --split tth-claude --split tth-types
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _discover_splits() -> dict[str, Path]:
    return {split.name: split for split in sorted(ROOT.glob("tth-*")) if (split / "tests").is_dir()}


def _run_split(name: str, cwd: Path, extra_args: list[str]) -> tuple[str, int, float, str]:
    env = {key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"}
    command = ["uv", "run", "pytest", "-q", "--tb=short", *extra_args]
    started = time.perf_counter()
    result = subprocess.run(command, cwd=cwd, capture_output=True, text=True, env=env)
    wall = time.perf_counter() - started
    output = (result.stdout + result.stderr).strip()
    return name, result.returncode, wall, output


def main(argv: list[str] | None = None) -> int:
    splits = _discover_splits()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--split",
        action="append",
        choices=sorted(splits),
        help="run only the named split(s); default: all",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=int(os.environ.get("TTH_SPLIT_JOBS", "4")),
        help="maximum number of split suites to run concurrently (default: 4)",
    )
    args, extra_args = parser.parse_known_args(argv)
    names = args.split or list(splits)
    started = time.perf_counter()

    with ThreadPoolExecutor(max_workers=max(1, min(len(names), args.jobs))) as pool:
        futures = [pool.submit(_run_split, name, splits[name], extra_args) for name in names]
        results = [future.result() for future in futures]

    failed = 0
    for name, returncode, wall, output in results:
        summary = output.splitlines()[-1] if output else ""
        status = "PASS" if returncode == 0 else "FAIL"
        print(f"[{status}] {name:16} {wall:5.1f}s  {summary}")
        if returncode != 0:
            failed += 1
            sys.stderr.write(f"\n--- {name} (exit {returncode}) ---\n{output}\n")

    total = time.perf_counter() - started
    print(f"Ran {len(results)} split suites in {total:.1f}s wall ({failed} failed)")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
