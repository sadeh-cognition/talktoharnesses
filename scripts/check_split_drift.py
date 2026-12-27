#!/usr/bin/env python3
"""Fail when a module vendored into the tth-<kind> splits has drifted between them.

The split-services decision keeps non-schema shared code (ACP transport, process
supervisor, path checks, the split HTTP surface) as a copy inside every split that
needs it. Copies are only safe while they stay identical, so this check normalizes
the per-split tokens (package name, service name, ``HarnessKind`` member, executable
env var) and diffs every vendored file across the splits that carry it. It also
fails when a split lacks a test every split must carry (``REQUIRED_TESTS``).

Usage: ``python scripts/check_split_drift.py [--verbose]``. Exit status 1 on drift.
"""

from __future__ import annotations

import argparse
import difflib
import re
import sys
from collections.abc import Mapping

from splits import SPLIT_SPECS as SPLITS
from splits import SplitSpec as Split

# Files that must be identical (after normalization) across every split that has
# them. ``True`` compares within each group (supervised vs SDK-managed); a group
# name string (e.g. ``"supervised"``) checks only splits in that group.
VENDORED_SOURCE: dict[str, bool | str] = {
    "acp/base_normalizer.py": False,
    "acp/connection.py": False,
    "acp/framing.py": False,
    "acp/grants.py": False,
    "acp/jsonrpc.py": False,
    "acp/pending.py": False,
    "acp/schemas/__init__.py": False,
    "acp/schemas/base.py": False,
    "acp/text_streams.py": False,
    "api.py": True,
    "asgi.py": False,
    "auth.py": False,
    "errors.py": False,
    "runtime/__init__.py": False,
    "runtime/discovery.py": False,
    "runtime/handle.py": False,
    "runtime/process_bound.py": False,
    "runtime/spec.py": False,
    "runtime/supervisor.py": False,
    "service.py": "supervised",
    "sessions.py": True,
    "settings.py": False,
    "shared/__init__.py": False,
    "shared/cli_command.py": False,
    "shared/command_check.py": False,
    "shared/compatibility.py": False,
    "shared/deadline.py": False,
    "shared/directories.py": False,
    "shared/login_cli.py": False,
    "shared/logs.py": False,
    "shared/model_calls.py": False,
    "shared/paths.py": False,
    "shared/policy.py": False,
    "shared/private_env.py": False,
    "shared/probe_handoff.py": False,
    "shared/process_tree.py": False,
    "shared/protobuf.py": False,
    "shared/questions.py": False,
    "shared/redaction.py": False,
    "shared/sdk.py": False,
    "shared/sse_decoder.py": False,
    "shared/streamed_text.py": False,
    "shared/windows_job.py": False,
    "sse.py": False,
    "telemetry.py": False,
    "testing.py": True,
    "urls.py": False,
}

VENDORED_TESTS: dict[str, bool] = {
    "acp/test_framing.py": False,
    "acp/test_jsonrpc.py": False,
    "test_adapter_conformance.py": False,
    "test_command_check.py": False,
    "test_deadline.py": False,
    "test_discovery.py": False,
    "test_login_cli.py": False,
    "test_logging_config.py": False,
    "test_private_env.py": False,
    "test_probe_handoff.py": False,
    "test_process_bound.py": False,
    "test_split_sessions.py": False,
    "test_streaming_contract.py": False,
    "test_streamed_text.py": False,
    "test_telemetry.py": False,
}

# Tests no split may be without: a new adapter has to keep the contract they
# check, where the other vendored files only have to match the copies that exist.
REQUIRED_TESTS: tuple[str, ...] = (
    "test_deadline.py",
    "test_probe_handoff.py",
    "test_streaming_contract.py",
)


# Files whose copies name their own kind (``HarnessKind.GROK``, the executable env
# var, the CLI name). Kind tokens are normalized only here, so a multi-kind branch
# in a genuinely shared module still has to match byte for byte.
KIND_PARAMETERIZED: frozenset[str] = frozenset(
    {
        "shared/paths.py",
        "testing.py",
        "test_adapter_conformance.py",
        "test_process_bound.py",
        "test_telemetry.py",
    }
)


def normalize(text: str, split: Split, relpath: str) -> str:
    text = text.replace(split.package, "tth_SPLIT")
    text = text.replace(f"tth-{split.kind}", "tth-SPLIT")
    if relpath not in KIND_PARAMETERIZED:
        return text
    text = re.sub(rf"\bHarnessKind\.{split.upper}\b", "HarnessKind.SPLIT", text)
    text = text.replace(
        f"TALKTOHARNESSES_{split.upper}_EXECUTABLE", "TALKTOHARNESSES_SPLIT_EXECUTABLE"
    )
    if split.executable is not None:
        text = text.replace(f'"{split.executable}"', '"SPLIT_EXECUTABLE"')
    return text


def check(files: Mapping[str, bool | str], subdir: str, *, verbose: bool) -> list[str]:
    problems: list[str] = []
    for relpath, grouped in sorted(files.items()):
        copies: dict[str, list[tuple[Split, str]]] = {}
        for split in SPLITS:
            if isinstance(grouped, str) and split.group != grouped:
                continue
            base = split.root / subdir
            if subdir == "src":
                base = base / split.package
            path = base / relpath
            if not path.exists():
                continue
            key = split.group if grouped else "all"
            copies.setdefault(key, []).append((split, normalize(path.read_text(), split, relpath)))
        for key, members in copies.items():
            if len(members) < 2:
                continue
            reference, reference_text = members[0]
            for split, text in members[1:]:
                if text == reference_text:
                    continue
                label = f"{subdir}/{relpath}" + (f" [{key}]" if grouped else "")
                problems.append(f"{label}: tth-{reference.kind} != tth-{split.kind}")
                if verbose:
                    diff = difflib.unified_diff(
                        reference_text.splitlines(),
                        text.splitlines(),
                        fromfile=f"tth-{reference.kind}/{subdir}/{relpath}",
                        tofile=f"tth-{split.kind}/{subdir}/{relpath}",
                        lineterm="",
                    )
                    problems.extend("    " + line for line in diff)
    return problems


def missing_tests() -> list[str]:
    """The required tests a split lacks."""
    return [
        f"tests/{relpath}: tth-{split.kind} has no copy"
        for relpath in REQUIRED_TESTS
        for split in SPLITS
        if not (split.root / "tests" / relpath).exists()
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--verbose", action="store_true", help="print unified diffs")
    args = parser.parse_args()
    problems = check(VENDORED_SOURCE, "src", verbose=args.verbose)
    problems += check(VENDORED_TESTS, "tests", verbose=args.verbose)
    problems += missing_tests()
    if problems:
        print("vendored split modules have drifted:")
        print("\n".join(problems))
        print("\nRe-sync the copies (or update VENDORED_* in scripts/check_split_drift.py).")
        return 1
    print("split copies are in sync")
    return 0


if __name__ == "__main__":
    sys.exit(main())
