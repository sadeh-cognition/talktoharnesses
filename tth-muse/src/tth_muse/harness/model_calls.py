"""A turn's model calls, read back from Muse Code's session journal.

Muse Code records every session in
``$XDG_DATA_HOME/muse/sessions/YYYY/MM/DD/<session_id>/session.jsonl`` (default
``~/.local/share/muse/sessions/YYYY/MM/DD/<session_id>/session.jsonl``).

Its durable ``runtime.session`` events (``payload.kind == "run"``) record:
- ``model_request_configured``: ``base_instructions`` (``INSTRUCTIONS``) and
  ``run_context_messages`` (developer context such as workspace identity,
  sandbox policy, security mode and rules files).
- ``started``: the turn's user prompt.
- ``reminder_installed``: injected developer reminders.
- ``model_input_trace_recorded``: marks each model call's request start.
- ``model_response_created``: the provider's ``response_id``.
- ``reasoning_committed`` / ``assistant_message_committed`` /
  ``assistant_tool_calls_committed``: the model's response items.
- ``model_completed``: ``model`` and ``usage`` (``input_tokens``,
  ``cache_read_tokens``/``cached_tokens``, ``output_tokens``,
  ``reasoning_tokens``).
- ``tool_result_batch_committed``: tool outputs returned to the model.
- ``terminal``: marks the run's end.

Muse records only active tool names (not full tool JSON schemas), so
``TOOLS`` is reported as ``unrecorded``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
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

from tth_muse.shared.redaction import redact_value

__all__ = [
    "await_turn_model_calls",
    "find_session_journal",
    "muse_data_dir",
    "parse_jsonl",
    "read_turn_model_calls",
]

logger = logging.getLogger(__name__)

_WAIT_SECONDS = 3.0
_POLL_SECONDS = 0.25


# --- paths -------------------------------------------------------------------


def muse_data_dir() -> Path:
    """Where Muse keeps its session data: ``$XDG_DATA_HOME/muse``, else ``~/.local/share/muse``."""
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    return base / "muse"


def find_session_journal(session_id: str, data_dir: Path | None = None) -> Path | None:
    """The ``session.jsonl`` file of ``session_id``."""
    sessions = (data_dir or muse_data_dir()) / "sessions"
    if not sessions.is_dir():
        return None
    matches = sorted(sessions.glob(f"**/{session_id}/session.jsonl"))
    return matches[-1] if matches else None


def parse_jsonl(text: str) -> list[dict[str, Any]]:
    """Parse JSONL records; an incomplete trailing line without newline is skipped."""
    lines = text.split("\n")
    partial = lines.pop() if lines else ""
    records: list[dict[str, Any]] = []
    for line in lines:
        if not line.strip():
            continue
        records.append(_record(json.loads(line)))
    if partial.strip():
        with contextlib.suppress(ValueError):
            records.append(_record(json.loads(partial)))
    return records


def _record(value: object) -> dict[str, Any]:
    mapping = _mapping(value)
    if mapping is None:
        msg = "muse journal line is not a JSON object"
        raise ValueError(msg)
    return mapping


# --- JSON helpers ------------------------------------------------------------


def _mapping(value: object) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    return {str(key): item for key, item in cast(dict[object, object], value).items()}


def _items(value: object) -> list[object]:
    return list(cast(list[object], value)) if isinstance(value, list) else []


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _micros_timestamp(value: object) -> datetime | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        with contextlib.suppress(OverflowError, OSError, ValueError):
            return datetime.fromtimestamp(value / 1_000_000.0, tz=UTC)
    return None


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


def _section(kind: PromptSectionKind, role: str | None, title: str, text: str) -> PromptSection:
    return PromptSection(
        digest=section_digest(kind, role, text), kind=kind, role=role, title=title, text=text
    )


def _parse_usage(usage: Mapping[str, Any] | None) -> ModelCallUsage | None:
    if not usage:
        return None
    input_tokens = _int(usage.get("input_tokens"))
    cached = _int(usage.get("cache_read_tokens"))
    if cached is None:
        cached = _int(usage.get("cached_tokens"))
    output_tokens = _int(usage.get("output_tokens"))
    reasoning = _int(usage.get("reasoning_tokens"))
    total_tokens = _int(usage.get("total_tokens"))
    if all(v is None for v in (input_tokens, cached, output_tokens, reasoning, total_tokens)):
        return None
    return ModelCallUsage(
        input_tokens=input_tokens,
        cached_input_tokens=cached,
        output_tokens=output_tokens,
        reasoning_output_tokens=reasoning,
        total_tokens=total_tokens,
    )


@dataclass(frozen=True, slots=True)
class _Entry:
    section: PromptSection
    recorded_at: datetime | None


@dataclass(slots=True)
class _Call:
    run_id: str
    input: tuple[_Entry, ...]
    model: str | None
    sent_at: datetime | None
    response_id: str | None = None
    completed_at: datetime | None = None
    usage: ModelCallUsage | None = None
    has_instructions: bool = False


def read_turn_model_calls(
    records: Iterable[Mapping[str, Any]],
    *,
    run_ids: tuple[str, ...],
    turn_id: UUID,
) -> TurnModelCallsCapture | None:
    """The model calls of Muse run(s) ``run_ids`` (primary turn id plus any
    steer follow-up runs), reported as TTH turn ``turn_id``; None while the
    journal does not yet show the run(s) reaching ``terminal``."""
    target_runs = tuple(rid for rid in run_ids if rid)
    if not target_runs:
        return None
    primary_run = target_runs[0]
    target_set = frozenset(target_runs)

    run_models: dict[str, str] = {}
    base_entry: _Entry | None = None
    context_entries: list[_Entry] = []
    history: list[_Entry] = []
    tool_titles: dict[str, str] = {}
    calls: list[_Call] = []
    open_calls: dict[str, _Call] = {}
    started_runs: set[str] = set()
    ended_runs: set[str] = set()

    def _current_input() -> tuple[_Entry, ...]:
        prefix = [base_entry] if base_entry is not None else []
        return (*prefix, *context_entries, *history)

    def _open_call(run_id: str, at: datetime | None) -> _Call:
        call = open_calls.get(run_id)
        if call is None:
            input_entries = _current_input()
            sent_at = at or max(
                (entry.recorded_at for entry in input_entries if entry.recorded_at is not None),
                default=None,
            )
            call = _Call(
                run_id=run_id,
                input=input_entries,
                model=run_models.get(run_id),
                sent_at=sent_at,
                has_instructions=base_entry is not None,
            )
            calls.append(call)
            open_calls[run_id] = call
        return call

    for rec in records:
        ptype = rec.get("payload_type")
        payload = _mapping(rec.get("payload")) or {}
        at = _micros_timestamp(rec.get("recorded_at"))

        if ptype == "run.model.configured":
            cfg = _mapping(payload.get("record")) or {}
            stream = _mapping(cfg.get("run_stream")) or {}
            rid = _str(stream.get("id"))
            mid = _str(cfg.get("model_id"))
            if rid and mid:
                run_models[rid] = mid
            continue

        if ptype != "runtime.session" or payload.get("kind") != "run":
            continue

        run_id = _str(payload.get("run_id"))
        event = _mapping(payload.get("event")) or {}
        kind = _str(event.get("kind")) or ""
        if not run_id:
            continue

        if kind == "started":
            started_runs.add(run_id)
            prompt = _str(event.get("prompt"))
            if prompt:
                history.append(
                    _Entry(
                        section=_section(PromptSectionKind.MESSAGE, "user", "User message", prompt),
                        recorded_at=at,
                    )
                )
        elif kind == "model_request_configured":
            base = _str(event.get("base_instructions"))
            if base:
                base_entry = _Entry(
                    section=_section(
                        PromptSectionKind.INSTRUCTIONS, "system", "Base instructions", base
                    ),
                    recorded_at=at,
                )
            ctx_msgs = _items(event.get("run_context_messages"))
            if ctx_msgs:
                next_ctx: list[_Entry] = []
                for raw_msg in ctx_msgs:
                    cm = _mapping(raw_msg)
                    if cm is None:
                        continue
                    text = _str(cm.get("text"))
                    if not text:
                        continue
                    role = _str(cm.get("role")) or "developer"
                    raw_title = _str(cm.get("id")) or _str(cm.get("source")) or "context"
                    title = raw_title.replace("_", " ").replace("-", " ").capitalize()
                    next_ctx.append(
                        _Entry(
                            section=_section(PromptSectionKind.MESSAGE, role, title, text),
                            recorded_at=at,
                        )
                    )
                if next_ctx:
                    context_entries = next_ctx
        elif kind == "reminder_installed":
            text = _str(event.get("rendered_text")) or _str(event.get("advisory_text"))
            if text:
                role = _str(event.get("delivery_role")) or "developer"
                history.append(
                    _Entry(
                        section=_section(PromptSectionKind.MESSAGE, role, "System reminder", text),
                        recorded_at=at,
                    )
                )
        elif kind == "model_input_trace_recorded":
            # A new model call begins: close any stale open call on this run.
            open_calls.pop(run_id, None)
            _open_call(run_id, at)
        elif kind == "model_response_created":
            call = _open_call(run_id, at)
            resp_id = _str(event.get("response_id"))
            if resp_id:
                call.response_id = resp_id
        elif kind == "reasoning_committed":
            text = _str(event.get("text"))
            encrypted = _str(event.get("encrypted_content"))
            if text:
                rtext = text
            elif encrypted:
                rtext = f"[encrypted reasoning, {len(encrypted)} characters]"
            else:
                rtext = "[reasoning]"
            history.append(
                _Entry(
                    section=_section(PromptSectionKind.REASONING, "assistant", "Reasoning", rtext),
                    recorded_at=at,
                )
            )
        elif kind == "assistant_message_committed":
            text = _str(event.get("text"))
            if text:
                history.append(
                    _Entry(
                        section=_section(
                            PromptSectionKind.MESSAGE, "assistant", "Assistant message", text
                        ),
                        recorded_at=at,
                    )
                )
        elif kind == "assistant_tool_calls_committed":
            for raw_tc in _items(event.get("tool_calls")):
                tc = _mapping(raw_tc)
                if tc is None:
                    continue
                name = _str(tc.get("name")) or "tool"
                call_id = _str(tc.get("call_id"))
                if call_id:
                    tool_titles[call_id] = name
                sent = {
                    key: tc[key] for key in ("call_id", "name", "args") if tc.get(key) is not None
                }
                history.append(
                    _Entry(
                        section=_section(
                            PromptSectionKind.TOOL_CALL, "assistant", name, _json(sent)
                        ),
                        recorded_at=at,
                    )
                )
        elif kind == "model_completed":
            call = _open_call(run_id, at)
            model = _str(event.get("model"))
            if model:
                call.model = model
            call.completed_at = at
            usage = _parse_usage(_mapping(event.get("usage")))
            if usage is not None:
                call.usage = usage
            open_calls.pop(run_id, None)
        elif kind == "tool_result_batch_committed":
            for raw_res in _items(event.get("results")):
                res = _mapping(raw_res)
                if res is None:
                    continue
                call_id = _str(res.get("tool_call_id")) or ""
                title = tool_titles.get(call_id) or "Tool"
                text = _str(res.get("text"))
                if text is None:
                    text = _json(res)
                history.append(
                    _Entry(
                        section=_section(
                            PromptSectionKind.TOOL_OUTPUT, "tool", f"{title} output", text
                        ),
                        recorded_at=at,
                    )
                )
        elif kind == "terminal":
            ended_runs.add(run_id)
            open_calls.pop(run_id, None)

    if primary_run not in ended_runs:
        return None
    # Every steer run that actually started must also have ended.
    active_steers = [
        rid for rid in target_runs[1:] if rid in started_runs and rid not in ended_runs
    ]
    if active_steers:
        return None

    turn_calls = [c for c in calls if c.run_id in target_set]
    sections: dict[str, PromptSection] = {}
    out_calls: list[ModelCall] = []
    for call in turn_calls:
        for entry in call.input:
            sections.setdefault(entry.section.digest, entry.section)
        out_calls.append(
            ModelCall(
                index=len(out_calls),
                response_id=call.response_id,
                model=call.model,
                sent_at=call.sent_at,
                completed_at=call.completed_at,
                input=tuple(entry.section.digest for entry in call.input),
                usage=call.usage,
            )
        )
    unrecorded: list[PromptSectionKind] = []
    if turn_calls and not any(c.has_instructions for c in turn_calls):
        unrecorded.append(PromptSectionKind.INSTRUCTIONS)
    unrecorded.append(PromptSectionKind.TOOLS)
    return TurnModelCallsCapture(
        turn_id=turn_id,
        calls=tuple(out_calls),
        sections=tuple(sections.values()),
        unrecorded=tuple(unrecorded),
    )


# --- polling wrapper ---------------------------------------------------------


def _unavailable(reason: str) -> TurnModelCallsReport:
    return TurnModelCallsReport(status=TurnModelCallsStatus.UNAVAILABLE, reason=reason)


def _read_file(
    session_id: str,
    run_ids: tuple[str, ...],
    turn_id: UUID,
    redaction_patterns: tuple[str, ...],
    data_dir: Path | None = None,
) -> tuple[Path | None, TurnModelCallsCapture | None]:
    path = find_session_journal(session_id, data_dir)
    if path is None:
        return None, None
    records = parse_jsonl(path.read_text(encoding="utf-8"))
    if redaction_patterns:
        records = cast(list[dict[str, Any]], redact_value(records, redaction_patterns))
    return path, read_turn_model_calls(records, run_ids=run_ids, turn_id=turn_id)


async def await_turn_model_calls(
    *,
    session_id: str,
    run_ids: tuple[str, ...],
    turn_id: UUID,
    redaction_patterns: tuple[str, ...] = (),
    data_dir: Path | None = None,
) -> TurnModelCallsReport:
    """The model calls of an ended Muse turn, read from its session journal."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _WAIT_SECONDS
    while True:
        try:
            path, capture = await asyncio.to_thread(
                _read_file, session_id, run_ids, turn_id, redaction_patterns, data_dir
            )
        except (OSError, ValueError, TypeError, KeyError) as exc:
            logger.warning("muse journal for session %s could not be read: %s", session_id, exc)
            return _unavailable("Muse's session record could not be read.")
        if capture is not None:
            return TurnModelCallsReport(status=TurnModelCallsStatus.RECORDED, capture=capture)
        if loop.time() >= deadline:
            if path is None:
                return _unavailable("Muse's session record was not found.")
            return _unavailable("Muse's session record never showed the turn ending.")
        await asyncio.sleep(_POLL_SECONDS)
