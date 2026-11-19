"""Reading a turn's model calls back from a Codex rollout file."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from tth_types.model_calls import (
    PromptSection,
    PromptSectionKind,
    TurnModelCallsCapture,
    section_digest,
)

from tth_codex.harness.rollout import find_rollout, parse_rollout, read_turn_model_calls

_SAMPLE = Path(__file__).parent / "data" / "rollout-turn.jsonl"
# A trimmed, scrubbed Codex 0.169.0 rollout of one four-call turn.
_SAMPLE_TURN = "01a1f31e-a9ad-77a3-9fb2-da24bb41b07c"

Record = dict[str, Any]


def _capture(records: list[Record], native_turn_id: str) -> TurnModelCallsCapture:
    capture = read_turn_model_calls(records, native_turn_id=native_turn_id, turn_id=uuid4())
    assert capture is not None
    return capture


def _titles(capture: TurnModelCallsCapture, index: int) -> list[str]:
    sections = {section.digest: section for section in capture.sections}
    return [sections[digest].title for digest in capture.calls[index].input]


def _section(capture: TurnModelCallsCapture, title: str) -> PromptSection:
    return next(section for section in capture.sections if section.title == title)


# --- synthetic rollout records -----------------------------------------------

_clock = iter(range(10_000))


def _at() -> str:
    second = next(_clock)
    return f"2026-11-19T10:{second // 60 % 60:02d}:{second % 60:02d}.000Z"


def _meta(base: str = "You are Codex.") -> Record:
    return {
        "timestamp": _at(),
        "type": "session_meta",
        "payload": {"id": "thread-1", "base_instructions": {"text": base}},
    }


def _event(kind: str, turn: str) -> Record:
    return {"timestamp": _at(), "type": "event_msg", "payload": {"type": kind, "turn_id": turn}}


def _context(model: str, turn: str) -> Record:
    return {
        "timestamp": _at(),
        "type": "turn_context",
        "payload": {"turn_id": turn, "model": model},
    }


def _item(payload: Record, seq: int | None = None, sampled: int | None = None) -> Record:
    record: Record = {"timestamp": _at(), "type": "response_item", "payload": payload}
    if seq is not None:
        record["metadata"] = {"history_sequence": seq, "sampled_through_sequence": sampled or 0}
    return record


def _message(role: str, *texts: str, seq: int | None = None, sampled: int | None = None) -> Record:
    part = "output_text" if role == "assistant" else "input_text"
    content = [{"type": part, "text": text} for text in texts]
    return _item({"type": "message", "role": role, "content": content}, seq, sampled)


def _call(call_id: str, name: str = "shell", seq: int | None = None, sampled: int | None = None):
    payload = {"type": "function_call", "call_id": call_id, "name": name, "arguments": "{}"}
    return _item(payload, seq, sampled)


def _output(call_id: str, text: str, seq: int | None = None, sampled: int | None = None):
    return _item({"type": "function_call_output", "call_id": call_id, "output": text}, seq, sampled)


def _usage(turn: str, response: str, input_tokens: int = 100, cached: int = 0) -> Record:
    return {
        "timestamp": _at(),
        "type": "token_usage_record",
        "payload": {
            "turn_id": turn,
            "response_id": response,
            "usage": {
                "input_tokens": input_tokens,
                "cached_input_tokens": cached,
                "output_tokens": 5,
                "reasoning_output_tokens": 1,
                "total_tokens": input_tokens + 5,
            },
        },
    }


def _turn_one() -> list[Record]:
    return [
        _meta(),
        _event("task_started", "t1"),
        _item({"type": "additional_tools", "role": "developer", "tools": [{"name": "shell"}]}, 1),
        _message("developer", "You are Codex.", seq=2),
        _message("user", "# AGENTS.md instructions for /w", "<environment_context>x", seq=3),
        _context("gpt-a", "t1"),
        _message("user", "hello", seq=4),
        _item({"type": "configuration_update", "reasoning": {"effort": "high"}}, 5),
        _call("c1", seq=6, sampled=5),
        _usage("t1", "resp-1", cached=0),
        _output("c1", "ok", seq=7, sampled=5),
        _message("assistant", "done", seq=8, sampled=7),
        _usage("t1", "resp-2", cached=90),
        _event("task_complete", "t1"),
    ]


# --- the sample ---------------------------------------------------------------


def test_sample_turn_reads_four_calls_with_their_inputs_and_usage() -> None:
    capture = _capture(parse_rollout(_SAMPLE.read_text()), _SAMPLE_TURN)

    assert [call.index for call in capture.calls] == [0, 1, 2, 3]
    context = [
        "Tools",
        "Base instructions",
        "Skills instructions",
        "Permissions instructions",
        "Collaboration mode",
        "Multi agent role",
        "Multi agent mode",
        "AGENTS.md",
        "Environment context",
        "User message",
    ]
    assert _titles(capture, 0) == context
    assert _titles(capture, 1) == [*context, "Assistant message", "exec", "exec output"]
    assert _titles(capture, 3) == [*context, "Assistant message", *["exec", "exec output"] * 3]
    # Each call repeats the one before it and adds what followed.
    for before, after in zip(capture.calls, capture.calls[1:], strict=False):
        assert after.input[: len(before.input)] == before.input

    first, second = capture.calls[0], capture.calls[1]
    assert first.response_id is not None and first.response_id.startswith("resp_03805f55")
    assert len({call.response_id for call in capture.calls}) == 4
    assert first.model == "gpt-6.2-sol"
    assert first.usage is not None and first.usage.input_tokens == 17785
    assert first.usage.cached_input_tokens == 0
    assert second.usage is not None and second.usage.cached_input_tokens == 17664
    assert str(first.sent_at) == "2026-11-19 09:23:56.514000+00:00"
    assert str(first.completed_at) == "2026-11-19 09:23:58.870000+00:00"


def test_sample_sections_are_kept_once_with_kinds_roles_and_digests() -> None:
    capture = _capture(parse_rollout(_SAMPLE.read_text()), _SAMPLE_TURN)

    digests = [section.digest for section in capture.sections]
    assert len(digests) == len(set(digests))
    assert set(capture.calls[-1].input) == set(digests)
    for section in capture.sections:
        assert section.digest == section_digest(section.kind, section.role, section.text)

    tools = _section(capture, "Tools")
    assert (tools.kind, tools.role) == (PromptSectionKind.TOOLS, "developer")
    assert json.loads(tools.text)[0]["name"] == "functions"
    base = _section(capture, "Base instructions")
    assert base.kind is PromptSectionKind.INSTRUCTIONS
    # The base instructions are sent once, as the developer message.
    assert sum(1 for s in capture.sections if s.kind is PromptSectionKind.INSTRUCTIONS) == 1
    exec_call = next(s for s in capture.sections if s.kind is PromptSectionKind.TOOL_CALL)
    assert json.loads(exec_call.text)["name"] == "exec"
    output = next(s for s in capture.sections if s.kind is PromptSectionKind.TOOL_OUTPUT)
    assert output.role == "tool"
    assert output.text.startswith("Script completed\n")
    assert _section(capture, "User message").text.startswith("what is AGE-145 about?")


# --- call boundaries ----------------------------------------------------------


def test_configuration_updates_are_not_sent_and_outputs_join_the_history() -> None:
    capture = _capture(_turn_one(), "t1")

    assert [call.response_id for call in capture.calls] == ["resp-1", "resp-2"]
    assert _titles(capture, 0) == [
        "Tools",
        "Base instructions",
        "AGENTS.md",
        "Environment context",
        "User message",
    ]
    assert _titles(capture, 1)[-2:] == ["shell", "shell output"]
    assert capture.calls[0].model == "gpt-a"
    assert capture.calls[1].usage is not None
    assert capture.calls[1].usage.cached_input_tokens == 90
    assert capture.unrecorded == ()


def test_a_later_turn_repeats_the_earlier_turns_sections() -> None:
    records = [
        *_turn_one(),
        _event("task_started", "t2"),
        _context("gpt-b", "t2"),
        _message("user", "again", seq=9),
        _message("assistant", "sure", seq=10, sampled=9),
        _usage("t2", "resp-3"),
        _event("task_complete", "t2"),
    ]
    first = _capture(records, "t1")
    second = _capture(records, "t2")

    assert len(second.calls) == 1
    call = second.calls[0]
    assert call.input[: len(first.calls[-1].input)] == first.calls[-1].input
    assert _titles(second, 0)[-2:] == ["Assistant message", "User message"]
    assert call.model == "gpt-b"
    # The second turn's sections include the first turn's, by the same digest.
    assert {s.digest for s in first.sections} <= {s.digest for s in second.sections}


def test_a_turn_not_ended_in_the_file_is_not_read_yet() -> None:
    records = _turn_one()[:-1]
    assert read_turn_model_calls(records, native_turn_id="t1", turn_id=uuid4()) is None
    aborted = [*records, _event("turn_aborted", "t1")]
    assert read_turn_model_calls(aborted, native_turn_id="t1", turn_id=uuid4()) is not None


def test_a_steer_recorded_while_a_call_runs_goes_to_the_next_call() -> None:
    records = [
        _meta(),
        _event("task_started", "t1"),
        _message("developer", "You are Codex.", seq=1),
        _message("user", "first", seq=2),
        # Recorded while the first call was answering: not sampled by it.
        _message("user", "steer", seq=3),
        _call("c1", seq=4, sampled=2),
        _usage("t1", "resp-1"),
        _output("c1", "ok", seq=5, sampled=2),
        _message("assistant", "done", seq=6, sampled=5),
        _usage("t1", "resp-2"),
        _event("task_complete", "t1"),
    ]
    capture = _capture(records, "t1")

    assert _titles(capture, 0) == ["Base instructions", "User message"]
    texts = {s.digest: s.text for s in capture.sections}
    second = [texts[digest] for digest in capture.calls[1].input]
    assert second[:3] == ["You are Codex.", "first", "steer"]
    assert second[-1] == "ok"


def test_without_usage_records_the_sampled_history_still_parts_the_calls() -> None:
    # An aborted turn: no call's usage was recorded.
    records = [
        _meta(),
        _event("task_started", "t1"),
        _message("developer", "You are Codex.", seq=1),
        _message("user", "hello", seq=2),
        _call("c1", seq=3, sampled=2),
        _output("c1", "ok", seq=4, sampled=2),
        _message("assistant", "done", seq=5, sampled=4),
        _event("turn_aborted", "t1"),
    ]
    capture = _capture(records, "t1")

    assert len(capture.calls) == 2
    assert capture.calls[0].usage is None
    assert _titles(capture, 0) == ["Base instructions", "User message"]
    assert _titles(capture, 1)[-2:] == ["shell", "shell output"]


def test_a_usage_record_without_an_open_call_is_not_a_call() -> None:
    records = [
        _meta(),
        _event("task_started", "t1"),
        _message("user", "hello", seq=1),
        _usage("t1", "resp-1"),
        _event("task_complete", "t1"),
    ]
    assert _capture(records, "t1").calls == ()


# A thread an older Codex (before 0.165) started.
def test_base_instructions_never_sent_as_a_message_are_sent_with_every_call() -> None:
    records = [
        _meta("Old base."),
        _event("task_started", "t1"),
        _message("user", "hello"),
        _message("assistant", "hi"),
        _usage("t1", "resp-1"),
        _event("task_complete", "t1"),
    ]
    capture = _capture(records, "t1")

    assert _titles(capture, 0) == ["Base instructions", "User message"]
    base = _section(capture, "Base instructions")
    assert (base.kind, base.role, base.text) == (
        PromptSectionKind.INSTRUCTIONS,
        "system",
        "Old base.",
    )


# --- item kinds ---------------------------------------------------------------


def test_reasoning_tool_outputs_and_other_items() -> None:
    records = [
        _meta(),
        _event("task_started", "t1"),
        _item(
            {
                "type": "message",
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "hello"},
                    {"type": "input_image", "image_url": "data:image/png;base64,AAAA"},
                ],
            },
            1,
        ),
        _item({"type": "reasoning", "summary": [], "encrypted_content": "x" * 40}, 2, 1),
        _item(
            {
                "type": "reasoning",
                "summary": [{"type": "summary_text", "text": "I think"}],
                "content": None,
            },
            3,
            1,
        ),
        _item(
            {
                "type": "custom_tool_call",
                "call_id": "c1",
                "name": "run",
                "namespace": "mcp__x",
                "input": "go",
                "status": "completed",
            },
            4,
            1,
        ),
        _usage("t1", "resp-1"),
        _item(
            {
                "type": "custom_tool_call_output",
                "call_id": "c1",
                "output": [{"type": "input_text", "text": "a"}, {"type": "input_image"}],
            },
            5,
            1,
        ),
        _item({"type": "compaction", "encrypted_content": "y" * 7}, 6, 1),
        _item({"type": "mystery_item", "role": "user", "value": 1}, 7, 1),
        _message("assistant", "done", seq=8, sampled=7),
        _usage("t1", "resp-2"),
        _event("task_complete", "t1"),
    ]
    capture = _capture(records, "t1")
    texts = {section.title: section.text for section in capture.sections}

    assert _titles(capture, 0) == ["Base instructions", "User message", "User message"]
    assert texts["Reasoning"] in {"[encrypted reasoning, 40 characters]", "I think"}
    reasoning = [s.text for s in capture.sections if s.kind is PromptSectionKind.REASONING]
    assert reasoning == ["[encrypted reasoning, 40 characters]", "I think"]
    call = _section(capture, "mcp__x.run")
    assert json.loads(call.text) == {
        "name": "run",
        "namespace": "mcp__x",
        "call_id": "c1",
        "input": "go",
    }
    assert texts["mcp__x.run output"] == "a\n[image]"
    assert texts["Compacted context"] == "[encrypted compacted context, 7 characters]"
    assert _section(capture, "Mystery item").kind is PromptSectionKind.OTHER
    assert "[image]" in [s.text for s in capture.sections if s.title == "User message"]


def test_message_titles_name_their_leading_tag() -> None:
    records = [
        _meta(),
        _event("task_started", "t1"),
        _message(
            "developer",
            "<skills_instructions>\nx",
            "<collaboration-mode>y",
            "plain",
            "<multi_agent_role>z",
        ),
        _message("system", "rules"),
        _message("assistant", "ok"),
        _usage("t1", "resp-1"),
        _event("task_complete", "t1"),
    ]
    capture = _capture(records, "t1")

    assert _titles(capture, 0) == [
        "Base instructions",
        "Skills instructions",
        "Collaboration mode",
        "Developer message",
        "Multi agent role",
        "System message",
    ]


# --- compaction ---------------------------------------------------------------


def test_compaction_with_a_replacement_history_replaces_what_later_calls_send() -> None:
    records = [
        *_turn_one(),
        {
            "timestamp": _at(),
            "type": "compacted",
            "payload": {
                "message": "",
                "replacement_history": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "hello"}],
                    },
                    {"type": "compaction", "encrypted_content": "zzz"},
                ],
            },
        },
        _event("task_started", "t2"),
        _message("user", "next", seq=20),
        _message("assistant", "fine", seq=21, sampled=20),
        _usage("t2", "resp-3"),
        _event("task_complete", "t2"),
    ]
    capture = _capture(records, "t2")

    assert _titles(capture, 0) == ["User message", "Compacted context", "User message"]
    first = _capture(records, "t1")
    hello = next(s.digest for s in first.sections if s.text == "hello")
    # The kept message is the same section the first turn sent.
    assert capture.calls[0].input[0] == hello


# --- the file -------------------------------------------------------------------


def test_parse_leaves_a_partly_written_last_line_for_the_next_read() -> None:
    complete = json.dumps(_event("task_started", "t1"))
    assert len(parse_rollout(f"{complete}\n{complete[:10]}")) == 1
    assert len(parse_rollout(f"{complete}\n\n{complete}")) == 2
    with pytest.raises(ValueError):
        parse_rollout("not json\n")
    with pytest.raises(ValueError):
        parse_rollout("[1]\n")


def test_find_rollout_looks_under_codex_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    assert find_rollout("abc") is None
    day = tmp_path / "sessions" / "2026" / "11" / "19"
    day.mkdir(parents=True)
    path = day / "rollout-2026-11-19T09-23-55-abc.jsonl"
    path.write_text("")
    (day / "rollout-2026-11-19T09-23-55-other.jsonl").write_text("")
    assert find_rollout("abc") == path
