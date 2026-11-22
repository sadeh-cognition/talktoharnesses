"""Shared helpers for reading a turn's model calls back from a harness's own records.

Vendored across every split and kept identical by ``scripts/check_split_drift.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID

from tth_types.model_calls import (
    ModelCall,
    ModelCallUsage,
    PromptSection,
    PromptSectionKind,
    TurnModelCallsCapture,
    TurnModelCallsReport,
    TurnModelCallsStatus,
    section_digest,
)

from tth_prime_agent.shared.redaction import redact

__all__ = [
    "CallDraft",
    "POLL_SECONDS",
    "SectionEntry",
    "TurnIndexTracker",
    "TurnRange",
    "WAIT_SECONDS",
    "as_int",
    "as_list",
    "as_mapping",
    "as_str",
    "build_capture",
    "make_section",
    "message_title",
    "parse_epoch_timestamp",
    "parse_iso_timestamp",
    "parse_jsonl",
    "poll_turn_model_calls",
    "redact_section",
    "to_json",
    "unavailable",
]

logger = logging.getLogger(__name__)

# How long a turn's model calls are waited for once the turn has ended: a
# harness can flush the end of a turn to its records after reporting the end.
WAIT_SECONDS = 3.0
POLL_SECONDS = 0.25

_LEADING_TAG = re.compile(r"\s*<([A-Za-z][A-Za-z0-9_\- ]{0,63})>")


# --- JSON & timestamp helpers ------------------------------------------------


def as_mapping(value: object) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    return {str(key): item for key, item in cast(dict[object, object], value).items()}


def as_list(value: object) -> list[object]:
    return list(cast(list[object], value)) if isinstance(value, list) else []


def as_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def as_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def to_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


def parse_iso_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def parse_epoch_timestamp(value: object, *, scale: float = 1.0) -> datetime | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        with contextlib.suppress(OverflowError, OSError, ValueError):
            return datetime.fromtimestamp(value / scale, tz=UTC)
    return None


def parse_jsonl(text: str, *, label: str = "session") -> list[dict[str, Any]]:
    """Parse JSONL object records; a trailing partial line without newline is skipped.

    Any complete line that is not a JSON object raises ``ValueError``.
    """
    lines = text.split("\n")
    partial = lines.pop() if lines else ""
    records: list[dict[str, Any]] = []
    for line in lines:
        if not line.strip():
            continue
        records.append(_json_object(json.loads(line), label=label))
    if partial.strip():
        with contextlib.suppress(ValueError):
            records.append(_json_object(json.loads(partial), label=label))
    return records


def _json_object(value: object, *, label: str) -> dict[str, Any]:
    mapping = as_mapping(value)
    if mapping is None:
        msg = f"{label} line is not a JSON object"
        raise ValueError(msg)
    return mapping


# --- sections & capture building ---------------------------------------------


def make_section(kind: PromptSectionKind, role: str | None, title: str, text: str) -> PromptSection:
    return PromptSection(
        digest=section_digest(kind, role, text), kind=kind, role=role, title=title, text=text
    )


def message_title(role: str, text: str, *, user_query_tag: bool = False) -> str:
    if text.startswith("# AGENTS.md instructions"):
        return "AGENTS.md"
    if user_query_tag and "<user_query>" in text:
        return "User message"
    tag = _LEADING_TAG.match(text)
    if tag is not None:
        name = tag.group(1)
        if user_query_tag and name == "user_query":
            return "User message"
        words = " ".join(name.replace("_", " ").replace("-", " ").split())
        return words[:1].upper() + words[1:]
    return f"{role[:1].upper()}{role[1:]} message"


@dataclass(frozen=True, slots=True)
class SectionEntry:
    """One section of a conversation's context as recorded."""

    section: PromptSection
    recorded_at: datetime | None = None
    sequence: int | None = None


@dataclass(slots=True)
class CallDraft:
    """One model call prior to final capture assembly and redaction."""

    input: tuple[SectionEntry, ...]
    model: str | None = None
    response_id: str | None = None
    sent_at: datetime | None = None
    completed_at: datetime | None = None
    usage: ModelCallUsage | None = None


def redact_section(section: PromptSection, patterns: Sequence[str]) -> PromptSection:
    """Redact ``section``'s text and title and recompute its digest over the redacted text."""
    if not patterns:
        return section
    text = redact(section.text, patterns)
    title = redact(section.title, patterns)
    if text == section.text and title == section.title:
        return section
    return PromptSection(
        digest=section_digest(section.kind, section.role, text),
        kind=section.kind,
        role=section.role,
        title=title,
        text=text,
    )


def build_capture(
    turn_id: UUID,
    calls: Sequence[CallDraft],
    *,
    unrecorded: tuple[PromptSectionKind, ...] = (),
    redaction_patterns: Sequence[str] = (),
) -> TurnModelCallsCapture:
    """Assemble a ``TurnModelCallsCapture`` with post-parse section redaction."""
    sections: dict[str, PromptSection] = {}
    redacted_cache: dict[tuple[PromptSectionKind, str | None, str, str], PromptSection] = {}
    out_calls: list[ModelCall] = []

    for call in calls:
        digests: list[str] = []
        for entry in call.input:
            sec = entry.section
            if redaction_patterns:
                key = (sec.kind, sec.role, sec.title, sec.text)
                cached = redacted_cache.get(key)
                if cached is None:
                    cached = redact_section(sec, redaction_patterns)
                    redacted_cache[key] = cached
                sec = cached
            sections.setdefault(sec.digest, sec)
            digests.append(sec.digest)
        sent_at = call.sent_at
        if sent_at is None:
            sent_at = max(
                (entry.recorded_at for entry in call.input if entry.recorded_at is not None),
                default=None,
            )
        out_calls.append(
            ModelCall(
                index=len(out_calls),
                response_id=call.response_id,
                model=call.model,
                sent_at=sent_at,
                completed_at=call.completed_at,
                input=tuple(digests),
                usage=call.usage,
            )
        )
    return TurnModelCallsCapture(
        turn_id=turn_id,
        calls=tuple(out_calls),
        sections=tuple(sections.values()),
        unrecorded=unrecorded,
    )


# --- polling wrapper ---------------------------------------------------------


def unavailable(reason: str) -> TurnModelCallsReport:
    return TurnModelCallsReport(status=TurnModelCallsStatus.UNAVAILABLE, reason=reason)


async def poll_turn_model_calls(
    read_once: Callable[[], tuple[bool, TurnModelCallsCapture | None]],
    *,
    label: str,
    session_id: str,
    missing_reason: str | None = None,
    read_errors: tuple[type[Exception], ...] = (OSError, ValueError, TypeError, KeyError),
    wait_seconds: float | None = None,
    poll_seconds: float | None = None,
) -> TurnModelCallsReport:
    """Poll ``read_once`` off the event loop until a capture is ready or the deadline expires."""
    wait = WAIT_SECONDS if wait_seconds is None else wait_seconds
    poll = POLL_SECONDS if poll_seconds is None else poll_seconds
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait
    while True:
        try:
            found, capture = await asyncio.to_thread(read_once)
        except read_errors as exc:
            logger.warning("%s session record %s could not be read: %s", label, session_id, exc)
            return unavailable(f"{label}'s session record could not be read.")
        if capture is not None:
            return TurnModelCallsReport(status=TurnModelCallsStatus.RECORDED, capture=capture)
        if loop.time() >= deadline:
            if not found:
                return unavailable(missing_reason or f"{label}'s session record was not found.")
            return unavailable(f"{label}'s session record never showed the turn ending.")
        await asyncio.sleep(poll)


# --- adapter turn-index bookkeeping ------------------------------------------


@dataclass(slots=True)
class TurnRange:
    """Inclusive 0-based native turn or user-message range owned by one TTH turn."""

    start: int
    end: int


class TurnIndexTracker:
    """Tracks 0-based native turn indices for one adapter session.

    Seeded once off the event loop on ``resume()`` so ``submit()`` never does
    blocking disk or SQLite I/O; failed submissions roll back cleanly.
    """

    def __init__(self) -> None:
        self._ranges: dict[UUID, TurnRange] = {}
        self._next_index = 0

    def reset(self) -> None:
        self._ranges.clear()
        self._next_index = 0

    def seed(self, prior_count: int) -> None:
        if prior_count > self._next_index:
            self._next_index = prior_count

    def begin(self, turn_id: UUID) -> TurnRange:
        existing = self._ranges.get(turn_id)
        if existing is not None:
            return existing
        idx = self._next_index
        self._next_index = idx + 1
        turn_range = TurnRange(start=idx, end=idx)
        self._ranges[turn_id] = turn_range
        return turn_range

    def rollback(self, turn_id: UUID) -> None:
        turn_range = self._ranges.pop(turn_id, None)
        if turn_range is not None and turn_range.end + 1 == self._next_index:
            self._next_index = turn_range.start

    def extend(self, turn_id: UUID) -> None:
        turn_range = self._ranges.get(turn_id)
        if turn_range is not None:
            turn_range.end = self._next_index
            self._next_index += 1

    def get(self, turn_id: UUID) -> TurnRange | None:
        return self._ranges.get(turn_id)

    def index_of(self, turn_id: UUID) -> int | None:
        turn_range = self._ranges.get(turn_id)
        return turn_range.start if turn_range is not None else None
