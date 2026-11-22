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

import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from tth_types.model_calls import (
    ModelCallUsage,
    PromptSectionKind,
    TurnModelCallsCapture,
    TurnModelCallsReport,
)

from tth_muse.shared.model_calls import (
    POLL_SECONDS,
    WAIT_SECONDS,
    CallDraft,
    SectionEntry,
    as_int,
    as_list,
    as_mapping,
    as_str,
    build_capture,
    make_section,
    parse_epoch_timestamp,
    parse_jsonl,
    poll_turn_model_calls,
    to_json,
)

__all__ = [
    "await_turn_model_calls",
    "find_session_journal",
    "muse_data_dir",
    "parse_jsonl",
    "read_turn_model_calls",
]

_WAIT_SECONDS = WAIT_SECONDS
_POLL_SECONDS = POLL_SECONDS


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


def _parse_usage(usage: Mapping[str, Any] | None) -> ModelCallUsage | None:
    if not usage:
        return None
    input_tokens = as_int(usage.get("input_tokens"))
    cached = as_int(usage.get("cache_read_tokens"))
    if cached is None:
        cached = as_int(usage.get("cached_tokens"))
    output_tokens = as_int(usage.get("output_tokens"))
    reasoning = as_int(usage.get("reasoning_tokens"))
    total_tokens = as_int(usage.get("total_tokens"))
    if all(v is None for v in (input_tokens, cached, output_tokens, reasoning, total_tokens)):
        return None
    return ModelCallUsage(
        input_tokens=input_tokens,
        cached_input_tokens=cached,
        output_tokens=output_tokens,
        reasoning_output_tokens=reasoning,
        total_tokens=total_tokens,
    )


@dataclass(slots=True)
class _Call:
    run_id: str
    draft: CallDraft
    has_instructions: bool = False


def read_turn_model_calls(
    records: Iterable[Mapping[str, Any]],
    *,
    run_ids: tuple[str, ...],
    turn_id: UUID,
    redaction_patterns: tuple[str, ...] = (),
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
    base_entry: SectionEntry | None = None
    context_entries: list[SectionEntry] = []
    history: list[SectionEntry] = []
    tool_titles: dict[str, str] = {}
    calls: list[_Call] = []
    open_calls: dict[str, _Call] = {}
    started_runs: set[str] = set()
    ended_runs: set[str] = set()

    def _current_input() -> tuple[SectionEntry, ...]:
        prefix = [base_entry] if base_entry is not None else []
        return (*prefix, *context_entries, *history)

    def _open_call(run_id: str, at: datetime | None) -> _Call:
        call = open_calls.get(run_id)
        if call is None:
            call = _Call(
                run_id=run_id,
                draft=CallDraft(
                    input=_current_input(),
                    model=run_models.get(run_id),
                    sent_at=at,
                ),
                has_instructions=base_entry is not None,
            )
            calls.append(call)
            open_calls[run_id] = call
        return call

    for rec in records:
        ptype = rec.get("payload_type")
        payload = as_mapping(rec.get("payload")) or {}
        at = parse_epoch_timestamp(rec.get("recorded_at"), scale=1_000_000.0)

        if ptype == "run.model.configured":
            cfg = as_mapping(payload.get("record")) or {}
            stream = as_mapping(cfg.get("run_stream")) or {}
            rid = as_str(stream.get("id"))
            mid = as_str(cfg.get("model_id"))
            if rid and mid:
                run_models[rid] = mid
            continue

        if ptype != "runtime.session" or payload.get("kind") != "run":
            continue

        run_id = as_str(payload.get("run_id"))
        event = as_mapping(payload.get("event")) or {}
        kind = as_str(event.get("kind")) or ""
        if not run_id:
            continue

        if kind == "started":
            started_runs.add(run_id)
            prompt = as_str(event.get("prompt"))
            if prompt:
                history.append(
                    SectionEntry(
                        make_section(PromptSectionKind.MESSAGE, "user", "User message", prompt),
                        recorded_at=at,
                    )
                )
        elif kind == "model_request_configured":
            base = as_str(event.get("base_instructions"))
            if base:
                base_entry = SectionEntry(
                    make_section(
                        PromptSectionKind.INSTRUCTIONS, "system", "Base instructions", base
                    ),
                    recorded_at=at,
                )
            ctx_msgs = as_list(event.get("run_context_messages"))
            if ctx_msgs:
                next_ctx: list[SectionEntry] = []
                for raw_msg in ctx_msgs:
                    cm = as_mapping(raw_msg)
                    if cm is None:
                        continue
                    text = as_str(cm.get("text"))
                    if not text:
                        continue
                    role = as_str(cm.get("role")) or "developer"
                    raw_title = as_str(cm.get("id")) or as_str(cm.get("source")) or "context"
                    title = raw_title.replace("_", " ").replace("-", " ").capitalize()
                    next_ctx.append(
                        SectionEntry(
                            make_section(PromptSectionKind.MESSAGE, role, title, text),
                            recorded_at=at,
                        )
                    )
                if next_ctx:
                    context_entries = next_ctx
        elif kind == "reminder_installed":
            text = as_str(event.get("rendered_text")) or as_str(event.get("advisory_text"))
            if text:
                role = as_str(event.get("delivery_role")) or "developer"
                history.append(
                    SectionEntry(
                        make_section(PromptSectionKind.MESSAGE, role, "System reminder", text),
                        recorded_at=at,
                    )
                )
        elif kind == "model_input_trace_recorded":
            open_calls.pop(run_id, None)
            _open_call(run_id, at)
        elif kind == "model_response_created":
            call = _open_call(run_id, at)
            resp_id = as_str(event.get("response_id"))
            if resp_id:
                call.draft.response_id = resp_id
        elif kind == "reasoning_committed":
            text = as_str(event.get("text"))
            encrypted = as_str(event.get("encrypted_content"))
            if text:
                rtext = text
            elif encrypted:
                rtext = f"[encrypted reasoning, {len(encrypted)} characters]"
            else:
                rtext = "[reasoning]"
            history.append(
                SectionEntry(
                    make_section(PromptSectionKind.REASONING, "assistant", "Reasoning", rtext),
                    recorded_at=at,
                )
            )
        elif kind == "assistant_message_committed":
            text = as_str(event.get("text"))
            if text:
                history.append(
                    SectionEntry(
                        make_section(
                            PromptSectionKind.MESSAGE, "assistant", "Assistant message", text
                        ),
                        recorded_at=at,
                    )
                )
        elif kind == "assistant_tool_calls_committed":
            for raw_tc in as_list(event.get("tool_calls")):
                tc = as_mapping(raw_tc)
                if tc is None:
                    continue
                name = as_str(tc.get("name")) or "tool"
                call_id = as_str(tc.get("call_id"))
                if call_id:
                    tool_titles[call_id] = name
                sent = {
                    key: tc[key] for key in ("call_id", "name", "args") if tc.get(key) is not None
                }
                history.append(
                    SectionEntry(
                        make_section(PromptSectionKind.TOOL_CALL, "assistant", name, to_json(sent)),
                        recorded_at=at,
                    )
                )
        elif kind == "model_completed":
            call = _open_call(run_id, at)
            model = as_str(event.get("model"))
            if model:
                call.draft.model = model
            call.draft.completed_at = at
            usage = _parse_usage(as_mapping(event.get("usage")))
            if usage is not None:
                call.draft.usage = usage
            open_calls.pop(run_id, None)
        elif kind == "tool_result_batch_committed":
            for raw_res in as_list(event.get("results")):
                res = as_mapping(raw_res)
                if res is None:
                    continue
                call_id = as_str(res.get("tool_call_id")) or ""
                title = tool_titles.get(call_id) or "Tool"
                text = as_str(res.get("text"))
                if text is None:
                    text = to_json(res)
                history.append(
                    SectionEntry(
                        make_section(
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
    # A steer delivered inside the primary run never creates a separate run id, so
    # only wait on steer ids that actually started as follow-up runs.
    if any(rid in started_runs and rid not in ended_runs for rid in target_runs[1:]):
        return None

    turn_calls = [c for c in calls if c.run_id in target_set]
    unrecorded: list[PromptSectionKind] = []
    if turn_calls and not any(c.has_instructions for c in turn_calls):
        unrecorded.append(PromptSectionKind.INSTRUCTIONS)
    unrecorded.append(PromptSectionKind.TOOLS)

    return build_capture(
        turn_id,
        [c.draft for c in turn_calls],
        unrecorded=tuple(unrecorded),
        redaction_patterns=redaction_patterns,
    )


# --- file reader & polling wrapper -------------------------------------------


def _read_file(
    session_id: str,
    run_ids: tuple[str, ...],
    turn_id: UUID,
    redaction_patterns: tuple[str, ...],
    data_dir: Path | None = None,
) -> tuple[bool, TurnModelCallsCapture | None]:
    path = find_session_journal(session_id, data_dir)
    if path is None:
        return False, None
    records = parse_jsonl(path.read_text(encoding="utf-8"), label="muse journal")
    return True, read_turn_model_calls(
        records, run_ids=run_ids, turn_id=turn_id, redaction_patterns=redaction_patterns
    )


async def await_turn_model_calls(
    *,
    session_id: str,
    run_ids: tuple[str, ...],
    turn_id: UUID,
    redaction_patterns: tuple[str, ...] = (),
    data_dir: Path | None = None,
) -> TurnModelCallsReport:
    """The model calls of an ended Muse turn, read from its session journal."""
    return await poll_turn_model_calls(
        lambda: _read_file(session_id, run_ids, turn_id, redaction_patterns, data_dir),
        label="Muse",
        session_id=session_id,
        wait_seconds=_WAIT_SECONDS,
        poll_seconds=_POLL_SECONDS,
    )
