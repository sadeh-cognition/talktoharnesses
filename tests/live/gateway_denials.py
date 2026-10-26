"""What the scope gateways of a live proxy denied, for checking against a gate's allowlist.

A provider CLI that starts calling an endpoint the gateway does not admit
fails with its own, unclear error (Cursor's "Connection stalled" was denied
``DashboardService`` RPCs; OpenCode's free models moving to
``/inference/v1`` failed as ``Forbidden``). The live proxy runs with
``TTH_GATEWAY_LOG_DENIED_PATHS=1``, so each scope gateway records every
denial, with its method and path, in ``denials.jsonl`` in the scope's state
directory before the 403 leaves. The file outlives the gateway container,
which a cold resume removes, until the scope is purged at teardown.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

from tests.live.external_proxy import scope_names

# The gateway's denials_file, in the scope state it mounts at /state.
DENIALS_FILE = "denials.jsonl"


@dataclass(frozen=True, order=True)
class Denial:
    """One request or connection a gateway refused; ``method`` and ``path`` are
    empty for a connection."""

    reason: str
    host: str
    path: str = ""
    method: str = ""

    def __str__(self) -> str:
        method = f" {self.method}" if self.method else ""
        return f"{self.reason}{method} {self.host}{self.path}"


@dataclass(frozen=True)
class ExpectedDenial:
    """A denial a gate accepts: ``host``, ``path`` and ``method`` are case-sensitive
    glob patterns.

    ``why`` says what the denied call is and why denying it is harmless.
    """

    host: str
    path: str = "*"
    why: str = ""
    method: str = "*"
    reason: str = "egress_denied"

    def matches(self, denial: Denial) -> bool:
        return (
            denial.reason == self.reason
            and fnmatchcase(denial.host, self.host)
            and fnmatchcase(denial.path, self.path)
            and fnmatchcase(denial.method, self.method)
        )


def parse_denials(text: str) -> list[Denial]:
    """The denials in a ``denials.jsonl`` text; a line still being written is left out."""
    complete = text[: text.rfind("\n") + 1]
    return [
        Denial(record["reason"], record["host"], record["path"], record["method"])
        for line in complete.splitlines()
        for record in (json.loads(line),)
    ]


def unexpected_denials(
    denials: Iterable[Denial], expected: Iterable[ExpectedDenial]
) -> Counter[Denial]:
    allowed = tuple(expected)
    return Counter(
        denial for denial in denials if not any(item.matches(denial) for item in allowed)
    )


def describe(denials: Counter[Denial]) -> str:
    return "; ".join(
        f"{denial} x{count}" if count > 1 else str(denial)
        for denial, count in sorted(denials.items())
    )


@dataclass(frozen=True)
class GatewayDenials:
    """The denials every scope gateway under a proxy's state directory recorded."""

    state: Path

    def denials(self) -> list[Denial]:
        found: list[Denial] = []
        for name in scope_names(self.state):
            path = self.state / name / DENIALS_FILE
            if path.is_file():
                found += parse_denials(path.read_text(encoding="utf-8"))
        return found
