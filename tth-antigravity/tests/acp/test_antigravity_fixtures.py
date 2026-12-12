"""Recorded agy ACP frames against the split's allowlists and normalizer.

``tests/fixtures/agy-<version>-*.jsonl`` are transcripts of a scripted ACP client
driving ``agy acp`` (workspace paths replaced by ``/workspace``). Every frame agy
sent must pass the protocol's strict validators, and the turns must normalize.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from tth_types.events import (
    ToolCompletedPayload,
    ToolOutputDeltaPayload,
    ToolRequestedPayload,
    ToolStartedPayload,
    UsageUpdatedPayload,
)
from tth_types.harness import CommandApprovalAction, InteractionAnswer

from tth_antigravity.acp.jsonrpc import JsonRpcNotification
from tth_antigravity.acp.normalizer import AcpSessionNormalizer
from tth_antigravity.acp.protocol import antigravity_acp_protocol
from tth_antigravity.acp.schemas.antigravity_ext import (
    ElicitationCreateParams,
    parse_antigravity_config_options,
)
from tth_antigravity.harness.adapter import (
    PendingElicitation,
    elicitation_content,
    elicitation_questions,
)
from tth_antigravity.harness.probe import modes_from_options

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


def _frames(name: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in (FIXTURES / name).read_text().splitlines() if line]


def _inbound(name: str) -> list[dict[str, Any]]:
    return [frame["msg"] for frame in _frames(name) if frame["dir"] == "in"]


ALL = sorted(path.name for path in FIXTURES.glob("agy-*.jsonl"))


@pytest.mark.parametrize("name", ALL)
def test_every_recorded_agy_frame_is_allowlisted(name: str) -> None:
    protocol = antigravity_acp_protocol()
    for msg in _inbound(name):
        method = msg.get("method")
        if method is None:
            continue
        assert protocol.is_inbound_method(method), method
        params = msg.get("params")
        if method == "session/update":
            assert protocol.parse_session_update(
                JsonRpcNotification(method="session/update", params=params)
            )
        else:
            validator = protocol.request_validators[method]
            assert validator(params), params


@pytest.mark.parametrize("name", ALL)
def test_recorded_config_results_parse(name: str) -> None:
    for msg in _inbound(name):
        result = msg.get("result")
        if isinstance(result, dict) and "configOptions" in result:
            options = parse_antigravity_config_options(result)
            assert {option.id for option in options} >= {"model", "thought_level"}


def test_the_recorded_command_turn_normalizes() -> None:
    normalizer = AcpSessionNormalizer()
    frames = _inbound("agy-1.4.12-permission-question-cancel-load.jsonl")
    session_id = next(
        msg["result"]["sessionId"]
        for msg in frames
        if isinstance(msg.get("result"), dict) and "sessionId" in msg["result"]
    )
    normalizer.set_session(session_id)
    normalizer.begin_turn(uuid4())
    events: list[Any] = []
    for msg in frames:
        if msg.get("method") == "session/update":
            update = msg["params"]["update"]
            if update.get("toolCallId") not in (None, "call_968099"):
                break
            events.extend(normalizer.on_session_update(msg["params"]))
        elif msg.get("method") == "session/request_permission":
            (request,) = normalizer.on_permission_request(msg["params"], interaction_id=uuid4())
            approval = request.request  # type: ignore[attr-defined]
            assert approval.tool_name == "run_command"
            assert approval.action == CommandApprovalAction.from_shell_line(
                "echo tth-probe-ok > probe.txt && cat probe.txt"
            )
    requested = [e for e in events if isinstance(e, ToolRequestedPayload)]
    assert [e.tool_name for e in requested] == ["run_command"]
    assert any(isinstance(e, ToolStartedPayload) for e in events)
    deltas = "".join(e.text for e in events if isinstance(e, ToolOutputDeltaPayload))
    assert "tth-probe-ok" in deltas
    (completed,) = [e for e in events if isinstance(e, ToolCompletedPayload)]
    assert "tth-probe-ok" in completed.output_tail


def test_the_recorded_elicitation_becomes_canonical_questions() -> None:
    (request,) = [
        msg
        for msg in _inbound("agy-1.4.12-elicitation-multi.jsonl")
        if msg.get("method") == "elicitation/create"
    ]
    questions, other_keys = elicitation_questions(
        ElicitationCreateParams.model_validate(request["params"])
    )
    assert [(q.id, q.question, q.multi_select) for q in questions] == [
        ("q1", "Pick a color", False),
        ("q2", "Pick fruits", True),
    ]
    assert [o.value for o in questions[1].options] == ["1", "2", "3"]
    assert other_keys == (("q1", "q1_other"), ("q2", "q2_other"))


def test_recorded_file_edits_report_no_output_text() -> None:
    normalizer = AcpSessionNormalizer()
    frames = _inbound("agy-1.4.12-file-and-web-tools.jsonl")
    normalizer.set_session(frames[1]["result"]["sessionId"])
    normalizer.begin_turn(uuid4())
    events: list[Any] = []
    for msg in frames:
        if msg.get("method") == "session/update":
            events.extend(normalizer.on_session_update(msg["params"]))
    names = [e.tool_name for e in events if isinstance(e, ToolCompletedPayload)]
    assert names == ["write_file", "write_file", "edit_file", "search_web"]
    assert not [e for e in events if isinstance(e, ToolOutputDeltaPayload)]


def test_a_question_without_options_takes_its_text_as_the_value() -> None:
    params = ElicitationCreateParams.model_validate(
        {
            "mode": "form",
            "message": "Questions",
            "requestedSchema": {
                "type": "object",
                "properties": {
                    "q1": {"type": "string", "title": "Name the release"},
                    "q2": {
                        "type": "string",
                        "title": "Pick a color",
                        "oneOf": [{"const": "1", "title": "Red"}],
                    },
                    "q2_other": {"type": "string", "title": "Other"},
                },
            },
        }
    )
    questions, other_keys = elicitation_questions(params)
    pending = PendingElicitation(rpc_id=7, questions=questions, other_keys=other_keys)
    answer = InteractionAnswer(interaction_id=uuid4(), answers={"q1": "Aurora", "q2": "teal"})
    assert elicitation_content(answer, pending) == {"q1": "Aurora", "q2_other": "teal"}


def test_the_recorded_1_5_14_session_normalizes_modes_usage_and_question() -> None:
    frames = _inbound("agy-1.5.14-command-question-usage.jsonl")
    session_result = next(
        msg["result"]
        for msg in frames
        if isinstance(msg.get("result"), dict) and "sessionId" in msg["result"]
    )
    options = parse_antigravity_config_options(session_result)
    assert [mode.id for mode in modes_from_options(options)] == [
        "default",
        "accept-edits",
        "auto",
        "plan",
    ]

    normalizer = AcpSessionNormalizer()
    normalizer.set_session(session_result["sessionId"])
    events: list[Any] = []
    # Replay both turns, closing the first on its prompt result (id 5).
    turn_active = False
    for msg in frames:
        method = msg.get("method")
        if method == "session/update":
            kind = msg["params"]["update"]["sessionUpdate"]
            if not turn_active and kind in {"tool_call", "agent_message_chunk"}:
                normalizer.begin_turn(uuid4())
                turn_active = True
            events.extend(normalizer.on_session_update(msg["params"]))
        elif method == "session/request_permission":
            (request,) = normalizer.on_permission_request(msg["params"], interaction_id=uuid4())
            approval = request.request  # type: ignore[attr-defined]
            assert approval.tool_name == "run_command"
            assert approval.action == CommandApprovalAction.from_shell_line(
                "echo tth-probe-ok > probe.txt && cat probe.txt"
            )
        elif method == "elicitation/create":
            questions, _ = elicitation_questions(
                ElicitationCreateParams.model_validate(msg["params"])
            )
            assert [option.label for option in questions[0].options] == [
                "(Recommended) Red",
                "Blue",
            ]
        elif isinstance(msg.get("result"), dict) and "stopReason" in msg["result"]:
            if not turn_active:
                normalizer.begin_turn(uuid4())
            events.extend(
                normalizer.on_prompt_terminal(
                    msg["result"]["stopReason"], usage=msg["result"].get("usage")
                )
            )
            normalizer.end_turn_context()
            turn_active = False

    usage = [e for e in events if isinstance(e, UsageUpdatedPayload)]
    # Context-window usage_update frames emit nothing; only the two prompt results do.
    # agy's input leaves out its cache reads (input, cache reads and output add
    # up to its total); the canonical input includes them.
    assert [
        (u.input_tokens, u.cached_input_tokens, u.output_tokens, u.total_tokens) for u in usage
    ] == [
        (10791 + 6579, 6579, 51, 17421),
        (4279 + 13537, 13537, 43, 17859),
    ]
