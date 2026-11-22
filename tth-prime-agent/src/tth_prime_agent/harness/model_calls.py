"""A turn's model calls, read back from Prime Agent's session JSONL file.

Prime Agent's ``native_session_id`` is the path of its JSONL session file
(``~/.prime/agent/sessions/<id>.jsonl``). Each line is a typed entry:
- ``custom_message``: injected harness context (e.g. ``harness_digest``).
- ``message`` with ``role="user"``: a user prompt (or mid-turn steer).
- ``message`` with ``role="assistant"``: one model call's response, carrying
  ``provider``, ``model``, ``responseId``, ``usage`` (``input``, ``cacheRead``,
  ``output``, ``totalTokens``), ``stopReason``, and ``content`` blocks
  (``thinking``, ``text``, ``toolCall``).
- ``message`` with ``role="toolResult"``: a tool's output (``toolCallId``,
  ``toolName``, ``content``).

Prime Agent does not persist its base system prompt or tool definitions in the
session file, so ``(INSTRUCTIONS, TOOLS)`` are reported as ``unrecorded``.
"""

from __future__ import annotations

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
from tth_types.usage import input_with_cache_reads

from tth_prime_agent.shared.model_calls import (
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
    parse_iso_timestamp,
    parse_jsonl,
    poll_turn_model_calls,
    to_json,
)

__all__ = [
    "await_turn_model_calls",
    "count_user_messages",
    "parse_jsonl",
    "read_turn_model_calls",
]

_WAIT_SECONDS = WAIT_SECONDS
_POLL_SECONDS = POLL_SECONDS

_UNRECORDED: tuple[PromptSectionKind, ...] = (
    PromptSectionKind.INSTRUCTIONS,
    PromptSectionKind.TOOLS,
)


def count_user_messages(session_file: str | Path) -> int:
    """How many user messages ``session_file`` already holds; 0 if absent."""
    path = Path(session_file)
    if not path.is_file():
        return 0
    try:
        records = parse_jsonl(path.read_text(encoding="utf-8"), label="prime agent session")
    except (OSError, ValueError):
        return 0
    count = 0
    for rec in records:
        if rec.get("type") == "message":
            msg = as_mapping(rec.get("message"))
            if msg is not None and msg.get("role") == "user":
                count += 1
    return count


def _timestamp(value: object) -> datetime | None:
    return parse_iso_timestamp(value) or parse_epoch_timestamp(value, scale=1000.0)


def _content_texts(content: object) -> list[str]:
    if isinstance(content, str):
        return [content] if content else []
    texts: list[str] = []
    for raw in as_list(content):
        if isinstance(raw, str) and raw:
            texts.append(raw)
        elif (part := as_mapping(raw)) is not None:
            text = as_str(part.get("text"))
            if text:
                texts.append(text)
            elif "image" in (as_str(part.get("type")) or ""):
                texts.append("[image]")
            else:
                texts.append(to_json(part))
    return texts


def _parse_usage(usage: Mapping[str, Any] | None) -> ModelCallUsage | None:
    if not usage:
        return None
    cached = as_int(usage.get("cacheRead"))
    input_tokens = input_with_cache_reads(usage.get("input"), cached)
    output_tokens = as_int(usage.get("output"))
    total_tokens = as_int(usage.get("totalTokens"))
    if all(v is None for v in (input_tokens, cached, output_tokens, total_tokens)):
        return None
    return ModelCallUsage(
        input_tokens=input_tokens,
        cached_input_tokens=cached,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
    )


# --- call reconstruction -----------------------------------------------------


@dataclass(slots=True)
class _Call:
    user_index: int
    draft: CallDraft
    stop_reason: str | None


def read_turn_model_calls(
    records: Iterable[Mapping[str, Any]],
    *,
    start_user_index: int,
    end_user_index: int,
    turn_id: UUID,
    redaction_patterns: tuple[str, ...] = (),
) -> TurnModelCallsCapture | None:
    """The model calls triggered by user messages ``[start_user_index..end_user_index]``
    (inclusive, 0-based); None while the file does not yet show the turn ending."""
    history: list[SectionEntry] = []
    calls: list[_Call] = []
    tool_titles: dict[str, str] = {}
    current_user = -1

    for rec in records:
        rtype = rec.get("type")
        at = _timestamp(rec.get("timestamp"))

        if rtype == "custom_message":
            custom_type = as_str(rec.get("customType")) or "context"
            title = custom_type.replace("_", " ").replace("-", " ").capitalize()
            for text in _content_texts(rec.get("content")):
                history.append(
                    SectionEntry(
                        make_section(PromptSectionKind.MESSAGE, "system", title, text),
                        recorded_at=at,
                    )
                )
        elif rtype == "message":
            msg = as_mapping(rec.get("message"))
            if msg is None:
                continue
            role = as_str(msg.get("role")) or ""
            msg_at = _timestamp(msg.get("timestamp")) or at

            if role == "user":
                current_user += 1
                for text in _content_texts(msg.get("content")):
                    history.append(
                        SectionEntry(
                            make_section(PromptSectionKind.MESSAGE, "user", "User message", text),
                            recorded_at=msg_at,
                        )
                    )
            elif role == "assistant":
                provider = as_str(msg.get("provider"))
                model_id = as_str(msg.get("model"))
                model = f"{provider}/{model_id}" if provider and model_id else model_id
                input_entries = tuple(history)
                sent_at = max(
                    (entry.recorded_at for entry in input_entries if entry.recorded_at is not None),
                    default=msg_at,
                )
                completed_at = at or msg_at
                calls.append(
                    _Call(
                        user_index=current_user,
                        draft=CallDraft(
                            input=input_entries,
                            model=model,
                            response_id=as_str(msg.get("responseId")),
                            sent_at=sent_at,
                            completed_at=completed_at,
                            usage=_parse_usage(as_mapping(msg.get("usage"))),
                        ),
                        stop_reason=as_str(msg.get("stopReason")),
                    )
                )

                for raw in as_list(msg.get("content")):
                    block = as_mapping(raw)
                    if block is None:
                        continue
                    btype = as_str(block.get("type")) or ""
                    if btype == "thinking":
                        thinking = as_str(block.get("thinking"))
                        sig = as_str(block.get("thinkingSignature"))
                        if thinking:
                            text = thinking
                        elif block.get("redacted") and sig:
                            text = f"[encrypted reasoning, {len(sig)} characters]"
                        else:
                            continue
                        history.append(
                            SectionEntry(
                                make_section(
                                    PromptSectionKind.REASONING, "assistant", "Reasoning", text
                                ),
                                recorded_at=completed_at,
                            )
                        )
                    elif btype == "text":
                        text = as_str(block.get("text"))
                        if text:
                            history.append(
                                SectionEntry(
                                    make_section(
                                        PromptSectionKind.MESSAGE,
                                        "assistant",
                                        "Assistant message",
                                        text,
                                    ),
                                    recorded_at=completed_at,
                                )
                            )
                    elif btype == "toolCall":
                        name = as_str(block.get("name")) or "tool"
                        call_id = as_str(block.get("id"))
                        if call_id:
                            tool_titles[call_id] = name
                        sent = {
                            key: block[key]
                            for key in ("id", "name", "arguments")
                            if block.get(key) is not None
                        }
                        history.append(
                            SectionEntry(
                                make_section(
                                    PromptSectionKind.TOOL_CALL, "assistant", name, to_json(sent)
                                ),
                                recorded_at=completed_at,
                            )
                        )
            elif role == "toolResult":
                call_id = as_str(msg.get("toolCallId")) or ""
                title = as_str(msg.get("toolName")) or tool_titles.get(call_id) or "Tool"
                texts = _content_texts(msg.get("content"))
                output = "\n".join(texts) if texts else ""
                history.append(
                    SectionEntry(
                        make_section(
                            PromptSectionKind.TOOL_OUTPUT, "tool", f"{title} output", output
                        ),
                        recorded_at=msg_at,
                    )
                )

    if current_user < start_user_index:
        return None
    turn_calls = [c for c in calls if start_user_index <= c.user_index <= end_user_index]
    if not turn_calls:
        return None
    if current_user <= end_user_index and turn_calls[-1].stop_reason == "toolUse":
        return None

    return build_capture(
        turn_id,
        [c.draft for c in turn_calls],
        unrecorded=_UNRECORDED,
        redaction_patterns=redaction_patterns,
    )


# --- file reader & polling wrapper -------------------------------------------


def _read_file(
    session_file: str,
    start_user_index: int,
    end_user_index: int,
    turn_id: UUID,
    redaction_patterns: tuple[str, ...],
) -> tuple[bool, TurnModelCallsCapture | None]:
    path = Path(session_file)
    if not path.is_file():
        return False, None
    records = parse_jsonl(path.read_text(encoding="utf-8"), label="prime agent session")
    return True, read_turn_model_calls(
        records,
        start_user_index=start_user_index,
        end_user_index=end_user_index,
        turn_id=turn_id,
        redaction_patterns=redaction_patterns,
    )


async def await_turn_model_calls(
    *,
    session_file: str,
    start_user_index: int,
    end_user_index: int,
    turn_id: UUID,
    redaction_patterns: tuple[str, ...] = (),
) -> TurnModelCallsReport:
    """The model calls of an ended Prime Agent turn, read from its session JSONL."""
    return await poll_turn_model_calls(
        lambda: _read_file(
            session_file, start_user_index, end_user_index, turn_id, redaction_patterns
        ),
        label="Prime Agent",
        session_id=session_file,
        wait_seconds=_WAIT_SECONDS,
        poll_seconds=_POLL_SECONDS,
    )
