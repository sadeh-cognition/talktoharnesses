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

import asyncio
import contextlib
import json
import logging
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
from tth_types.usage import input_with_cache_reads

from tth_prime_agent.shared.redaction import redact_value

__all__ = [
    "await_turn_model_calls",
    "count_user_messages",
    "parse_jsonl",
    "read_turn_model_calls",
]

logger = logging.getLogger(__name__)

_WAIT_SECONDS = 3.0
_POLL_SECONDS = 0.25

_UNRECORDED: tuple[PromptSectionKind, ...] = (
    PromptSectionKind.INSTRUCTIONS,
    PromptSectionKind.TOOLS,
)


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
        msg = "prime agent session line is not a JSON object"
        raise ValueError(msg)
    return mapping


def count_user_messages(session_file: str | Path) -> int:
    """How many user messages ``session_file`` already holds; 0 if absent."""
    path = Path(session_file)
    if not path.is_file():
        return 0
    try:
        records = parse_jsonl(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    count = 0
    for rec in records:
        if rec.get("type") == "message":
            msg = _mapping(rec.get("message"))
            if msg is not None and msg.get("role") == "user":
                count += 1
    return count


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


def _timestamp(value: object) -> datetime | None:
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo is not None else None
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        with contextlib.suppress(OverflowError, OSError, ValueError):
            return datetime.fromtimestamp(value / 1000.0, tz=UTC)
    return None


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


def _section(kind: PromptSectionKind, role: str | None, title: str, text: str) -> PromptSection:
    return PromptSection(
        digest=section_digest(kind, role, text), kind=kind, role=role, title=title, text=text
    )


def _content_texts(content: object) -> list[str]:
    if isinstance(content, str):
        return [content] if content else []
    texts: list[str] = []
    for raw in _items(content):
        if isinstance(raw, str) and raw:
            texts.append(raw)
        elif (part := _mapping(raw)) is not None:
            text = _str(part.get("text"))
            if text:
                texts.append(text)
            elif "image" in (_str(part.get("type")) or ""):
                texts.append("[image]")
            else:
                texts.append(_json(part))
    return texts


def _parse_usage(usage: Mapping[str, Any] | None) -> ModelCallUsage | None:
    if not usage:
        return None
    cached = _int(usage.get("cacheRead"))
    input_tokens = input_with_cache_reads(usage.get("input"), cached)
    output_tokens = _int(usage.get("output"))
    total_tokens = _int(usage.get("totalTokens"))
    if all(v is None for v in (input_tokens, cached, output_tokens, total_tokens)):
        return None
    return ModelCallUsage(
        input_tokens=input_tokens,
        cached_input_tokens=cached,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
    )


# --- call reconstruction -----------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Entry:
    section: PromptSection
    recorded_at: datetime | None


@dataclass(slots=True)
class _Call:
    user_index: int
    input: tuple[_Entry, ...]
    model: str | None
    response_id: str | None
    sent_at: datetime | None
    completed_at: datetime | None
    usage: ModelCallUsage | None
    stop_reason: str | None


def read_turn_model_calls(
    records: Iterable[Mapping[str, Any]],
    *,
    start_user_index: int,
    end_user_index: int,
    turn_id: UUID,
) -> TurnModelCallsCapture | None:
    """The model calls triggered by user messages ``[start_user_index..end_user_index]``
    (inclusive, 0-based); None while the file does not yet show the turn ending."""
    history: list[_Entry] = []
    calls: list[_Call] = []
    tool_titles: dict[str, str] = {}
    current_user = -1

    for rec in records:
        rtype = rec.get("type")
        at = _timestamp(rec.get("timestamp"))

        if rtype == "custom_message":
            custom_type = _str(rec.get("customType")) or "context"
            title = custom_type.replace("_", " ").replace("-", " ").capitalize()
            for text in _content_texts(rec.get("content")):
                history.append(
                    _Entry(
                        section=_section(PromptSectionKind.MESSAGE, "system", title, text),
                        recorded_at=at,
                    )
                )
        elif rtype == "message":
            msg = _mapping(rec.get("message"))
            if msg is None:
                continue
            role = _str(msg.get("role")) or ""
            msg_at = _timestamp(msg.get("timestamp")) or at

            if role == "user":
                current_user += 1
                for text in _content_texts(msg.get("content")):
                    history.append(
                        _Entry(
                            section=_section(
                                PromptSectionKind.MESSAGE, "user", "User message", text
                            ),
                            recorded_at=msg_at,
                        )
                    )
            elif role == "assistant":
                provider = _str(msg.get("provider"))
                model_id = _str(msg.get("model"))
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
                        input=input_entries,
                        model=model,
                        response_id=_str(msg.get("responseId")),
                        sent_at=sent_at,
                        completed_at=completed_at,
                        usage=_parse_usage(_mapping(msg.get("usage"))),
                        stop_reason=_str(msg.get("stopReason")),
                    )
                )

                # Append assistant response blocks to history for subsequent calls.
                for raw in _items(msg.get("content")):
                    block = _mapping(raw)
                    if block is None:
                        continue
                    btype = _str(block.get("type")) or ""
                    if btype == "thinking":
                        thinking = _str(block.get("thinking"))
                        sig = _str(block.get("thinkingSignature"))
                        if thinking:
                            text = thinking
                        elif block.get("redacted") and sig:
                            text = f"[encrypted reasoning, {len(sig)} characters]"
                        else:
                            continue
                        history.append(
                            _Entry(
                                section=_section(
                                    PromptSectionKind.REASONING, "assistant", "Reasoning", text
                                ),
                                recorded_at=completed_at,
                            )
                        )
                    elif btype == "text":
                        text = _str(block.get("text"))
                        if text:
                            history.append(
                                _Entry(
                                    section=_section(
                                        PromptSectionKind.MESSAGE,
                                        "assistant",
                                        "Assistant message",
                                        text,
                                    ),
                                    recorded_at=completed_at,
                                )
                            )
                    elif btype == "toolCall":
                        name = _str(block.get("name")) or "tool"
                        call_id = _str(block.get("id"))
                        if call_id:
                            tool_titles[call_id] = name
                        sent = {
                            key: block[key]
                            for key in ("id", "name", "arguments")
                            if block.get(key) is not None
                        }
                        history.append(
                            _Entry(
                                section=_section(
                                    PromptSectionKind.TOOL_CALL, "assistant", name, _json(sent)
                                ),
                                recorded_at=completed_at,
                            )
                        )
            elif role == "toolResult":
                call_id = _str(msg.get("toolCallId")) or ""
                title = _str(msg.get("toolName")) or tool_titles.get(call_id) or "Tool"
                texts = _content_texts(msg.get("content"))
                output = "\n".join(texts) if texts else ""
                history.append(
                    _Entry(
                        section=_section(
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
    # Still running if the last assistant call ended on toolUse and no later turn started.
    if current_user <= end_user_index and turn_calls[-1].stop_reason == "toolUse":
        return None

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
    return TurnModelCallsCapture(
        turn_id=turn_id,
        calls=tuple(out_calls),
        sections=tuple(sections.values()),
        unrecorded=_UNRECORDED,
    )


# --- polling wrapper ---------------------------------------------------------


def _unavailable(reason: str) -> TurnModelCallsReport:
    return TurnModelCallsReport(status=TurnModelCallsStatus.UNAVAILABLE, reason=reason)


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
    records = parse_jsonl(path.read_text(encoding="utf-8"))
    if redaction_patterns:
        records = cast(list[dict[str, Any]], redact_value(records, redaction_patterns))
    return True, read_turn_model_calls(
        records,
        start_user_index=start_user_index,
        end_user_index=end_user_index,
        turn_id=turn_id,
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
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _WAIT_SECONDS
    while True:
        try:
            found, capture = await asyncio.to_thread(
                _read_file,
                session_file,
                start_user_index,
                end_user_index,
                turn_id,
                redaction_patterns,
            )
        except (OSError, ValueError, TypeError, KeyError) as exc:
            logger.warning("prime agent session file %s could not be read: %s", session_file, exc)
            return _unavailable("Prime Agent's session record could not be read.")
        if capture is not None:
            return TurnModelCallsReport(status=TurnModelCallsStatus.RECORDED, capture=capture)
        if loop.time() >= deadline:
            if not found:
                return _unavailable("Prime Agent's session record was not found.")
            return _unavailable("Prime Agent's session record never showed the turn ending.")
        await asyncio.sleep(_POLL_SECONDS)
