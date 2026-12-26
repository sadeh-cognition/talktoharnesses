"""Claude normalizer thinking/tool/result path coverage."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from tth_types.enums import ApprovalDecision, ErrorCode, FileOperation, ToolOutcome
from tth_types.errors import DomainError
from tth_types.events import (
    AssistantMessageDeltaPayload,
    CostUpdatedPayload,
    InteractionRequestedPayload,
    ReasoningCompletedPayload,
    ReasoningDeltaPayload,
    ReasoningStartedPayload,
    ToolCompletedPayload,
    ToolRequestedPayload,
    TurnCompletedPayload,
    TurnFailedPayload,
    TurnInterruptedPayload,
    UsageUpdatedPayload,
)
from tth_types.harness import (
    ApprovalRequestPayload,
    CommandApprovalAction,
    FileApprovalAction,
)

from tth_claude.harness.normalizer import (
    ClaudeNormalizer,
    _as_int,
)
from tth_claude.harness.schemas import (
    ClaudeAssistantMessage,
    ClaudeResultMessage,
    ClaudeSystemMessage,
    ClaudeTextBlock,
    ClaudeThinkingBlock,
    ClaudeToolResultBlock,
    ClaudeToolUseBlock,
    ClaudeUserMessage,
)
from tth_claude.shared.questions import canonical_questions


def test_thinking_tool_result_and_terminal_variants() -> None:
    n = ClaudeNormalizer()
    n.set_redaction_patterns(("SECRET",))
    n.set_session("sess-1")
    n.import_seen(frozenset({"seen"}), frozenset({"off"}))
    native, offsets = n.export_seen()
    assert "seen" in native and "off" in offsets

    turn = uuid4()
    n.begin_turn(turn)
    assert n.on_message(ClaudeSystemMessage(subtype="init", data={})) == []

    events = n.on_message(
        ClaudeAssistantMessage(
            content=[
                ClaudeThinkingBlock(thinking="think SECRET"),
                ClaudeTextBlock(text="hello SECRET"),
                ClaudeToolUseBlock(id="t1", name="Bash", input={"cmd": "ls"}),
            ],
            model="claude",
            session_id="sess-1",
        )
    )
    assert any(isinstance(e, ReasoningStartedPayload) for e in events)
    assert any(isinstance(e, ReasoningDeltaPayload) and "[REDACTED]" in e.text for e in events)
    assert any(isinstance(e, AssistantMessageDeltaPayload) for e in events)
    assert any(isinstance(e, ToolRequestedPayload) for e in events)

    completed = n.on_message(
        ClaudeUserMessage(
            content=[
                ClaudeToolResultBlock(tool_use_id="t1", content="ok", is_error=False),
                ClaudeToolResultBlock(tool_use_id="unknown", content="x", is_error=True),
            ],
            session_id="sess-1",
        )
    )
    assert any(
        isinstance(e, ToolCompletedPayload) and e.outcome is ToolOutcome.SUCCESS for e in completed
    )

    terminal = n.finish_turn(
        ClaudeResultMessage(
            subtype="success",
            session_id="sess-1",
            is_error=False,
            stop_reason="end_turn",
            result="done",
            usage={"input_tokens": 1, "output_tokens": 2, "total_tokens": 3},
        ),
        interrupted=False,
    )
    assert any(isinstance(e, ReasoningCompletedPayload) for e in terminal)
    assert any(isinstance(e, UsageUpdatedPayload) for e in terminal)
    assert any(isinstance(e, TurnCompletedPayload) for e in terminal)

    n.begin_turn(uuid4())
    failed = n.finish_turn(
        ClaudeResultMessage(
            subtype="error",
            session_id="sess-1",
            is_error=True,
            errors=["boom"],
            stop_reason=None,
            result=None,
            usage=None,
        ),
        interrupted=False,
    )
    assert any(isinstance(e, TurnFailedPayload) and "boom" in e.message for e in failed)

    n.begin_turn(uuid4())
    interrupted = n.finish_turn(
        ClaudeResultMessage(
            subtype="error",
            session_id="sess-1",
            is_error=True,
            errors=["interrupted"],
            stop_reason=None,
            result=None,
            usage=None,
        ),
        interrupted=True,
    )
    assert any(isinstance(e, TurnInterruptedPayload) for e in interrupted)

    n.begin_turn(uuid4())
    with pytest.raises(DomainError) as mismatch:
        n.finish_turn(
            ClaudeResultMessage(
                subtype="success",
                session_id="other",
                is_error=False,
                stop_reason="end_turn",
                result="x",
                usage=None,
            ),
            interrupted=False,
        )
    assert mismatch.value.code is ErrorCode.PROTOCOL_ERROR

    with pytest.raises(DomainError):
        ClaudeNormalizer().finish_turn(
            ClaudeResultMessage(
                subtype="success",
                session_id="s",
                is_error=False,
                stop_reason="end_turn",
                result="x",
                usage=None,
            ),
            interrupted=False,
        )

    assert _as_int(3) == 3
    assert _as_int("3") is None


@pytest.mark.parametrize(
    ("errors", "result", "expected"),
    [
        # CLI 2.1: a 404 ``model_not_found`` ends in a "success" result that
        # is an error, lists no errors and carries the reason as its text.
        (
            None,
            "There's an issue with the selected model (claude-x). It may not "
            "exist or you may not have access to it. token SECRET",
            "There's an issue with the selected model (claude-x). It may not "
            "exist or you may not have access to it. token [REDACTED]",
        ),
        (["boom", "bang"], "ignored", "boom; bang"),
        (["boom SECRET"], None, "boom [REDACTED]"),
        (None, None, "claude turn failed"),
        ([], "", "claude turn failed"),
        # Blank entries and blank text name no reason.
        (["", " "], "\n", "claude turn failed"),
        (["", " boom "], None, "boom"),
        ([""], " the text\n", "the text"),
    ],
)
def test_failed_turn_message_names_the_reason(
    errors: list[str] | None, result: str | None, expected: str
) -> None:
    n = ClaudeNormalizer()
    n.set_redaction_patterns(("SECRET",))
    n.set_session("sess-1")
    n.begin_turn(uuid4())

    events = n.finish_turn(
        ClaudeResultMessage(
            subtype="success",
            session_id="sess-1",
            is_error=True,
            errors=errors,
            result=result,
        ),
        interrupted=False,
    )

    failed = events[-1]
    assert isinstance(failed, TurnFailedPayload)
    assert failed.message == expected


@pytest.mark.parametrize(
    ("subtype", "errors", "expected"),
    [
        # A CLI error that words nothing still says which one it was.
        ("error_max_turns", None, "claude turn failed: error_max_turns"),
        ("error_max_budget_usd", [""], "claude turn failed: error_max_budget_usd"),
        ("error_max_turns", ["Reached 5 turns"], "Reached 5 turns"),
    ],
)
def test_failed_turn_without_a_worded_reason_names_its_subtype(
    subtype: str, errors: list[str] | None, expected: str
) -> None:
    n = ClaudeNormalizer()
    n.set_session("sess-1")
    n.begin_turn(uuid4())

    events = n.finish_turn(
        ClaudeResultMessage(subtype=subtype, session_id="sess-1", is_error=True, errors=errors),
        interrupted=False,
    )

    failed = events[-1]
    assert isinstance(failed, TurnFailedPayload)
    assert (failed.error_code, failed.message) == ("provider_error", expected)


def test_a_turn_failed_outside_its_result_has_its_message_redacted() -> None:
    n = ClaudeNormalizer()
    n.set_redaction_patterns(("SECRET",))
    n.set_session("sess-1")
    n.begin_turn(uuid4())

    events = n.fail_active_turn(
        error_code="provider_error", message="bad header SECRET", interrupted=False
    )

    failed = events[-1]
    assert isinstance(failed, TurnFailedPayload)
    assert failed.message == "bad header [REDACTED]"


_MODEL_NOT_FOUND = (
    "There's an issue with the selected model (claude-x). It may not exist or "
    "you may not have access to it."
)


@pytest.mark.parametrize(
    ("result", "api_error_status", "expected"),
    [
        (_MODEL_NOT_FOUND, 404, "model_unavailable"),
        # A wrong gateway path is answered 404 too, and names no model.
        ("API Error: 404 Not Found", 404, "provider_error"),
        ("the provider's reason", 429, "provider_rate_limited"),
        ("API Error: 429 Too Many Requests", None, "provider_rate_limited"),
        ("the provider's reason", 529, "provider_overloaded"),
        ("the provider's reason", 500, "provider_error"),
        ("the provider's reason", None, "provider_error"),
        ("API Error: Repeated 529 Overloaded errors", None, "provider_overloaded"),
        # A status that puts the request at fault is not overturned by the words.
        ("API Error: 400 the server is overloaded", 400, "provider_error"),
        ("API Error: 401 the server is overloaded", 401, "authentication_failed"),
    ],
)
def test_failed_turn_code_names_a_request_the_provider_turned_away(
    result: str, api_error_status: int | None, expected: str
) -> None:
    n = ClaudeNormalizer()
    n.set_session("sess-1")
    n.begin_turn(uuid4())

    events = n.finish_turn(
        ClaudeResultMessage(
            subtype="success",
            session_id="sess-1",
            is_error=True,
            result=result,
            api_error_status=api_error_status,
        ),
        interrupted=False,
    )

    failed = events[-1]
    assert isinstance(failed, TurnFailedPayload)
    assert failed.error_code == expected


def test_assistant_message_error_tag_fails_turn_as_rate_limited() -> None:
    """Claude CLI attaches error='rate_limit' on synthetic error assistant messages."""
    n = ClaudeNormalizer()
    n.set_session("sess-1")
    n.begin_turn(uuid4())
    n.on_message(
        ClaudeAssistantMessage(
            session_id="sess-1",
            content=[ClaudeTextBlock(text="You've hit your limit")],
            error="rate_limit",
        )
    )
    # Even if the CLI does not mark is_error=True on the result, the turn fails.
    events = n.finish_turn(
        ClaudeResultMessage(
            subtype="success",
            session_id="sess-1",
            is_error=False,
            result="You've hit your limit",
        ),
        interrupted=False,
    )
    failed = events[-1]
    assert isinstance(failed, TurnFailedPayload)
    assert (failed.error_code, failed.message) == ("provider_rate_limited", "You've hit your limit")


def test_continue_after_clears_previous_assistant_error_tag() -> None:
    n = ClaudeNormalizer()
    n.set_session("sess-1")
    n.begin_turn(uuid4())
    n.on_message(
        ClaudeAssistantMessage(
            session_id="sess-1",
            content=[ClaudeTextBlock(text="You've hit your limit")],
            error="rate_limit",
        )
    )
    n.continue_after(
        ClaudeResultMessage(subtype="success", session_id="sess-1", is_error=False, result="")
    )
    events = n.finish_turn(
        ClaudeResultMessage(subtype="success", session_id="sess-1", is_error=False, result="ok"),
        interrupted=False,
    )
    assert isinstance(events[-1], TurnCompletedPayload)


@pytest.mark.asyncio
async def test_lifecycle_ends_turn_immediately_on_synthetic_assistant_error() -> None:
    from tth_claude.harness.lifecycle import TurnLifecycle
    from tth_claude.harness.schemas import ClaudeCommandLifecycle

    emitted: list[object] = []
    n = ClaudeNormalizer()
    n.set_session("sess-1")
    lifecycle = TurnLifecycle(
        n,
        emit=emitted.extend,
        retire=lambda exc: (_ for _ in ()).throw(exc),
        stop=lambda: (_ for _ in ()).throw(AssertionError("unexpected stop")),
    )
    lifecycle.begin(uuid4(), "cmd-1")
    await lifecycle.on_native(ClaudeCommandLifecycle(command_uuid="cmd-1", state="started"))
    await lifecycle.on_native(
        ClaudeAssistantMessage(
            session_id="sess-1",
            content=[ClaudeTextBlock(text="You've hit your limit")],
            error="rate_limit",
        )
    )
    await lifecycle.on_native(
        ClaudeResultMessage(
            subtype="success",
            session_id="sess-1",
            is_error=False,
            result="You've hit your limit",
        )
    )
    assert not lifecycle.active
    failed = emitted[-1]
    assert isinstance(failed, TurnFailedPayload)
    assert failed.error_code == "provider_rate_limited"


def test_permission_request_mapping() -> None:
    n = ClaudeNormalizer()
    n.set_session("s")
    with pytest.raises(DomainError):
        n.on_permission_request(
            tool_name="Bash",
            tool_input={"command": "ls"},
            interaction_id=uuid4(),
        )
    n.begin_turn(uuid4())
    events = n.on_permission_request(
        tool_name="Bash",
        tool_input={"command": "ls"},
        interaction_id=uuid4(),
    )
    assert events
    assert ApprovalDecision.ALLOW_ONCE in events[0].request.available_decisions  # type: ignore[attr-defined]
    assert events[0].request.command_args == ("ls",)  # type: ignore[attr-defined]
    assert events[0].request.summary == "Claude tool permission: Bash: ls"  # type: ignore[attr-defined]
    # Claude Code's shell on Windows: shown like Bash, matched by no rule.
    shown = n.on_permission_request(
        tool_name="PowerShell",
        tool_input={"command": "Set-Content a.txt 'x'", "description": "Write a.txt"},
        interaction_id=uuid4(),
    )[0]
    assert isinstance(shown, InteractionRequestedPayload)
    powershell = shown.request
    assert isinstance(powershell, ApprovalRequestPayload)
    assert powershell.command_args == ("Set-Content a.txt 'x'",)
    assert powershell.summary == "Claude tool permission: PowerShell: Set-Content a.txt 'x'"
    assert powershell.action is None
    read = n.on_permission_request(
        tool_name="Read", tool_input={"file_path": "/repo/a"}, interaction_id=uuid4()
    )
    assert read[0].request.summary == "Claude tool permission: Read"  # type: ignore[attr-defined]
    assert n.fail_active_turn(error_code="x", message="y", interrupted=False)
    assert n.fail_active_turn(error_code="x", message="y", interrupted=False) == []


@pytest.mark.parametrize(
    "tool_name,tool_input,path,operation",
    [
        ("Read", {"file_path": "/repo/AGENTS.md"}, "/repo/AGENTS.md", FileOperation.READ),
        ("Read", {}, None, FileOperation.READ),
        ("Read", {"file_path": 3}, None, FileOperation.READ),
        ("Glob", {"pattern": "**/*.py"}, ".", FileOperation.READ),
        ("Glob", {"pattern": "*.py", "path": "/repo"}, "/repo", FileOperation.READ),
        ("Glob", {"pattern": "../*"}, ".", None),
        ("Glob", {"pattern": "/outside/*"}, ".", None),
        ("Grep", {"pattern": "foo"}, ".", FileOperation.READ),
        ("Grep", {"pattern": "foo", "path": "/repo"}, "/repo", FileOperation.READ),
        ("Bash", {"command": "cat AGENTS.md"}, None, None),
    ],
)
def test_file_permission_scope(
    tool_name: str, tool_input: dict[str, Any], path: str | None, operation: FileOperation | None
) -> None:
    normalizer = ClaudeNormalizer()
    normalizer.begin_turn(uuid4())
    event = normalizer.on_permission_request(
        tool_name=tool_name, tool_input=tool_input, interaction_id=uuid4()
    )[0]
    assert isinstance(event, InteractionRequestedPayload)
    assert isinstance(event.request, ApprovalRequestPayload)
    assert event.request.path == path
    assert event.request.operation == operation


@pytest.mark.parametrize(
    "tool_name,tool_input,action",
    [
        # The shell line is one argv element, never split.
        (
            "Bash",
            {"command": "git status && ls"},
            CommandApprovalAction.from_shell_line("git status && ls"),
        ),
        ("Bash", {"command": "   "}, None),
        ("Bash", {"command": ["ls", "-la"]}, None),
        (
            "Write",
            {"file_path": "/repo/new.py", "content": "x"},
            FileApprovalAction(path="/repo/new.py", operation=FileOperation.CREATE),
        ),
        (
            "Edit",
            {"file_path": "/repo/a.py", "old_string": "a", "new_string": "b"},
            FileApprovalAction(path="/repo/a.py", operation=FileOperation.MODIFY),
        ),
        (
            "MultiEdit",
            {"file_path": "/repo/a.py", "edits": []},
            FileApprovalAction(path="/repo/a.py", operation=FileOperation.MODIFY),
        ),
        (
            "NotebookEdit",
            {"notebook_path": "/repo/a.ipynb", "new_source": ""},
            FileApprovalAction(path="/repo/a.ipynb", operation=FileOperation.MODIFY),
        ),
        ("Edit", {"file_path": ""}, None),
        ("NotebookEdit", {"file_path": "/repo/a.ipynb"}, None),
        # Reads, searches, and anything else stay manual-only.
        ("Read", {"file_path": "/repo/a.py"}, None),
        ("Grep", {"pattern": "x", "path": "/repo"}, None),
        ("WebFetch", {"url": "https://example.com", "command": "ls"}, None),
    ],
)
def test_permission_request_action_comes_from_structured_input_only(
    tool_name: str, tool_input: dict[str, Any], action: object
) -> None:
    normalizer = ClaudeNormalizer()
    normalizer.begin_turn(uuid4())
    event = normalizer.on_permission_request(
        tool_name=tool_name, tool_input=tool_input, interaction_id=uuid4()
    )[0]
    assert isinstance(event, InteractionRequestedPayload)
    request = event.request
    assert isinstance(request, ApprovalRequestPayload)
    assert request.action == action
    if isinstance(action, CommandApprovalAction):
        assert request.command_args == action.argv
    else:
        assert request.command_args is None
    if isinstance(action, FileApprovalAction):
        assert (request.path, request.operation) == (action.path, action.operation)


def _write_request(file_path: str) -> ApprovalRequestPayload:
    normalizer = ClaudeNormalizer()
    normalizer.begin_turn(uuid4())
    event = normalizer.on_permission_request(
        tool_name="Write",
        tool_input={"file_path": file_path, "content": "x"},
        interaction_id=uuid4(),
    )[0]
    assert isinstance(event, InteractionRequestedPayload)
    assert isinstance(event.request, ApprovalRequestPayload)
    return event.request


def test_write_over_an_existing_file_asks_to_modify(tmp_path: Path) -> None:
    target = tmp_path / "out.txt"
    assert _write_request(str(target)).action == FileApprovalAction(
        path=str(target), operation=FileOperation.CREATE
    )
    target.write_text("old")
    # A create rule on out.txt no longer covers overwriting it.
    request = _write_request(str(target))
    assert request.action == FileApprovalAction(path=str(target), operation=FileOperation.MODIFY)
    assert request.operation is FileOperation.MODIFY


@pytest.mark.parametrize("dangling", [False, True])
def test_write_through_a_symlink_asks_to_modify(tmp_path: Path, dangling: bool) -> None:
    workspace = tmp_path / "ws"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    if not dangling:
        (outside / "secret.txt").write_text("x")
    link = workspace / "link"
    link.symlink_to(outside / "secret.txt")
    # Not a create under the workspace: the proxy resolves a MODIFY to its target.
    assert _write_request(str(link)).operation is FileOperation.MODIFY


def test_relative_write_target_stays_create() -> None:
    assert _write_request("rel/new.py").operation is FileOperation.CREATE


def test_assistant_message_usage_accumulates_and_the_result_replaces_it() -> None:
    """A long turn reports its tokens as it goes, then settles on the result."""
    normalizer = ClaudeNormalizer()
    normalizer.set_session("sess-1")
    normalizer.begin_turn(uuid4())

    def assistant(message_id: str, input_tokens: int, output_tokens: int):
        return normalizer.on_message(
            ClaudeAssistantMessage(
                content=[ClaudeTextBlock(text="thinking out loud")],
                model="claude-a",
                session_id="sess-1",
                message_id=message_id,
                usage={
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "cache_read_input_tokens": 4,
                },
            )
        )

    # Each request's cache reads count in its input: 10 + 4.
    first = next(e for e in assistant("m1", 10, 3) if isinstance(e, UsageUpdatedPayload))
    assert (first.input_tokens, first.output_tokens, first.cached_input_tokens) == (14, 3, 4)

    second = next(e for e in assistant("m2", 20, 5) if isinstance(e, UsageUpdatedPayload))
    assert (second.input_tokens, second.output_tokens, second.cached_input_tokens) == (
        38,
        8,
        8,
    )

    # A re-delivered message must not be counted twice.
    assert not [e for e in assistant("m2", 20, 5) if isinstance(e, UsageUpdatedPayload)]

    terminal = normalizer.finish_turn(
        ClaudeResultMessage(
            subtype="success",
            session_id="sess-1",
            usage={
                "input_tokens": 31,
                "output_tokens": 9,
                "cache_read_input_tokens": 8,
            },
        ),
        interrupted=False,
    )
    final = next(e for e in terminal if isinstance(e, UsageUpdatedPayload))
    # The result reports the turn's authoritative total, superseding the
    # running one rather than adding to it: its cache reads are added to its
    # own input once (31 + 8), not to the running total's.
    assert (final.input_tokens, final.output_tokens, final.cached_input_tokens) == (
        39,
        9,
        8,
    )


def test_model_usage_is_aggregated_without_inventing_total() -> None:
    normalizer = ClaudeNormalizer()
    normalizer.set_session("sess-1")
    turn_id = uuid4()
    normalizer.begin_turn(turn_id)

    events = normalizer.finish_turn(
        ClaudeResultMessage(
            subtype="success",
            session_id="sess-1",
            usage={"input_tokens": 999, "output_tokens": 999},
            model_usage={
                "claude-a": {
                    "inputTokens": 10,
                    "outputTokens": 3,
                    "cacheReadInputTokens": 5,
                    "totalTokens": 13,
                },
                "claude-b": {
                    "inputTokens": 20,
                    "outputTokens": 4,
                    "cacheReadInputTokens": 6,
                },
            },
        ),
        interrupted=False,
    )

    usage = next(event for event in events if isinstance(event, UsageUpdatedPayload))
    # Every model's cache reads count in the input: (10 + 5) + (20 + 6).
    assert usage.input_tokens == 41
    assert usage.output_tokens == 7
    assert usage.cached_input_tokens == 11
    assert usage.total_tokens is None


def _assistant_usage(usage: dict[str, object]) -> UsageUpdatedPayload | None:
    normalizer = ClaudeNormalizer()
    normalizer.set_session("sess-1")
    normalizer.begin_turn(uuid4())
    events = normalizer.on_message(
        ClaudeAssistantMessage(
            content=[ClaudeTextBlock(text="hi")],
            model="claude-a",
            session_id="sess-1",
            message_id="m1",
            usage=usage,
        )
    )
    return next((e for e in events if isinstance(e, UsageUpdatedPayload)), None)


def _result_usage(**fields: Any) -> UsageUpdatedPayload | None:
    normalizer = ClaudeNormalizer()
    normalizer.set_session("sess-1")
    normalizer.begin_turn(uuid4())
    events = normalizer.finish_turn(
        ClaudeResultMessage(subtype="success", session_id="sess-1", **fields),
        interrupted=False,
    )
    return next((e for e in events if isinstance(e, UsageUpdatedPayload)), None)


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        # Input plus cache reads; cache creation is not added.
        (
            {
                "input_tokens": 7,
                "output_tokens": 2,
                "cache_read_input_tokens": 100,
                "cache_creation_input_tokens": 50,
            },
            (107, 2, 100),
        ),
        # No cache-read figure: the reported input stands.
        ({"input_tokens": 7, "output_tokens": 2}, (7, 2, None)),
        # No input figure: input stays unreported, not made up from the cache reads.
        ({"output_tokens": 2, "cache_read_input_tokens": 100}, (None, 2, 100)),
    ],
)
def test_claude_input_includes_cache_reads_in_both_usage_blocks(
    usage: dict[str, object], expected: tuple[int | None, int | None, int | None]
) -> None:
    """The canonical input counts the cached part, on requests and on the result."""
    for reported in (_assistant_usage(usage), _result_usage(usage=usage)):
        assert reported is not None
        assert (
            reported.input_tokens,
            reported.output_tokens,
            reported.cached_input_tokens,
        ) == expected


@pytest.mark.parametrize(
    ("model_usage", "expected"),
    [
        (
            {"claude-a": {"inputTokens": 7, "outputTokens": 2, "cacheReadInputTokens": 100}},
            (107, 2, 100),
        ),
        ({"claude-a": {"inputTokens": 7, "outputTokens": 2}}, (7, 2, None)),
        ({"claude-a": {"outputTokens": 2, "cacheReadInputTokens": 100}}, (None, 2, 100)),
        # One model's cache reads never fill in another model's missing input.
        (
            {
                "claude-a": {"inputTokens": 7, "cacheReadInputTokens": 3},
                "claude-b": {"outputTokens": 2, "cacheReadInputTokens": 100},
            },
            (10, 2, 103),
        ),
    ],
)
def test_result_model_usage_input_includes_cache_reads(
    model_usage: dict[str, object], expected: tuple[int | None, int | None, int | None]
) -> None:
    reported = _result_usage(
        usage={"input_tokens": 999, "cache_read_input_tokens": 999},
        model_usage=model_usage,
    )
    assert reported is not None
    assert (
        reported.input_tokens,
        reported.output_tokens,
        reported.cached_input_tokens,
    ) == expected


def test_a_steered_turn_adds_each_querys_cache_reads_once() -> None:
    """Carried top-level query usage is canonical already and is summed, not normalized again."""
    normalizer = ClaudeNormalizer()
    normalizer.set_session("sess-1")
    turn_id = uuid4()
    normalizer.begin_turn(turn_id)

    def result(input_tokens: int, cache_reads: int) -> ClaudeResultMessage:
        return ClaudeResultMessage(
            subtype="success",
            session_id="sess-1",
            usage={
                "input_tokens": input_tokens,
                "output_tokens": 1,
                "cache_read_input_tokens": cache_reads,
            },
        )

    held = next(
        e for e in normalizer.continue_after(result(5, 20)) if isinstance(e, UsageUpdatedPayload)
    )
    assert (held.input_tokens, held.cached_input_tokens) == (25, 20)
    terminal = normalizer.finish_turn(result(6, 30), interrupted=False)
    final = next(e for e in terminal if isinstance(e, UsageUpdatedPayload))
    assert (final.input_tokens, final.output_tokens, final.cached_input_tokens) == (61, 2, 50)


@pytest.mark.parametrize(
    "model_usage",
    [
        {"claude": {"input_tokens": 100, "output_tokens": 20}},
        {"claude": {"unrecognized": 100}},
    ],
)
def test_unrecognized_model_usage_falls_back_to_top_level_usage(
    model_usage: dict[str, object],
) -> None:
    normalizer = ClaudeNormalizer()
    normalizer.set_session("sess-1")
    normalizer.begin_turn(uuid4())

    events = normalizer.finish_turn(
        ClaudeResultMessage(
            subtype="success",
            session_id="sess-1",
            usage={"input_tokens": 10, "output_tokens": 3},
            model_usage=model_usage,
        ),
        interrupted=False,
    )

    usage = next(event for event in events if isinstance(event, UsageUpdatedPayload))
    assert usage.input_tokens == 10
    assert usage.output_tokens == 3


def test_unrecognized_usage_is_omitted() -> None:
    normalizer = ClaudeNormalizer()
    normalizer.set_session("sess-1")
    normalizer.begin_turn(uuid4())

    events = normalizer.finish_turn(
        ClaudeResultMessage(
            subtype="success",
            session_id="sess-1",
            usage={"unrecognized": 10},
            model_usage={"claude": {"unrecognized": 20}},
        ),
        interrupted=False,
    )

    assert not any(isinstance(event, UsageUpdatedPayload) for event in events)
    assert any(isinstance(event, TurnCompletedPayload) for event in events)


def test_structured_question_mapping() -> None:
    from tth_types.enums import InteractionKind

    n = ClaudeNormalizer()
    with pytest.raises(DomainError):
        n.on_question_request(questions=(), interaction_id=uuid4())
    n.begin_turn(uuid4())
    questions = canonical_questions([{"question": "Pick", "options": [{"label": "A"}]}])
    event = n.on_question_request(questions=questions, interaction_id=uuid4())[0]
    assert event.kind is InteractionKind.STRUCTURED_QUESTION  # type: ignore[attr-defined]
    assert event.request.questions == questions  # type: ignore[attr-defined]


@pytest.mark.parametrize("outcome", ["success", "error", "interrupted"])
@pytest.mark.parametrize("amount", [0.0, 0.123456789])
def test_reported_cost_precedes_terminal_event(outcome: str, amount: float) -> None:
    normalizer = ClaudeNormalizer()
    turn_id = uuid4()
    normalizer.begin_turn(turn_id)

    events = normalizer.finish_turn(
        ClaudeResultMessage(
            subtype=outcome,
            session_id="session",
            is_error=outcome != "success",
            total_cost_usd=amount,
        ),
        interrupted=outcome == "interrupted",
    )

    assert events[:-1] == [CostUpdatedPayload(turn_id=turn_id, cost=str(amount), currency="USD")]
    terminal_type = {
        "success": TurnCompletedPayload,
        "error": TurnFailedPayload,
        "interrupted": TurnInterruptedPayload,
    }[outcome]
    assert isinstance(events[-1], terminal_type)


@pytest.mark.parametrize("amount", [None, -1.0, float("nan"), float("inf")])
def test_missing_or_invalid_cost_is_not_reported(amount: float | None) -> None:
    normalizer = ClaudeNormalizer()
    normalizer.begin_turn(uuid4())
    events = normalizer.finish_turn(
        ClaudeResultMessage(
            subtype="success",
            session_id="session",
            total_cost_usd=amount,
            usage={"input_tokens": 3, "output_tokens": 1},
        ),
        interrupted=False,
    )
    assert len(events) == 2
    assert isinstance(events[0], UsageUpdatedPayload)
    assert isinstance(events[1], TurnCompletedPayload)


def test_completed_message_names_the_model_that_wrote_it() -> None:
    from tth_types.events import AssistantMessageCompletedPayload

    n = ClaudeNormalizer()
    n.set_session("sess-1")

    def turn(model: str) -> list[str | None]:
        n.begin_turn(uuid4())
        n.on_message(
            ClaudeAssistantMessage(
                content=[ClaudeTextBlock(text="hello")],
                model=model,
                session_id="sess-1",
            )
        )
        terminal = n.finish_turn(
            ClaudeResultMessage(
                subtype="success",
                session_id="sess-1",
                is_error=False,
                stop_reason="end_turn",
                result="hello",
            ),
            interrupted=False,
        )
        return [e.model for e in terminal if isinstance(e, AssistantMessageCompletedPayload)]

    assert turn("claude-opus-5-5") == ["claude-opus-5-5"]
    assert turn("") == [None]


def test_a_steered_turn_adds_up_its_queries_usage_and_ends_once() -> None:
    """A steer run as the turn's next query keeps the turn; each result counts its own query."""
    normalizer = ClaudeNormalizer()
    normalizer.set_session("sess-1")
    turn_id = uuid4()
    normalizer.begin_turn(turn_id)

    def result(input_tokens: int, output_tokens: int) -> ClaudeResultMessage:
        return ClaudeResultMessage(
            subtype="success",
            session_id="sess-1",
            total_cost_usd=0.5,
            usage={"input_tokens": input_tokens, "output_tokens": output_tokens},
        )

    first = result(10, 3)
    held = normalizer.continue_after(first)
    assert normalizer.active_turn_id == turn_id
    assert [e.type for e in held] == ["usage_updated"]
    terminal = normalizer.finish_turn(result(12, 2), interrupted=False)
    usage = next(e for e in terminal if isinstance(e, UsageUpdatedPayload))
    assert (usage.turn_id, usage.input_tokens, usage.output_tokens) == (turn_id, 22, 5)
    assert [e.type for e in terminal][-1] == "turn_completed"
    assert normalizer.active_turn_id is None


@pytest.mark.parametrize(
    "result",
    [
        ClaudeResultMessage(subtype="success", session_id="sess-1"),
        {"type": "result", "subtype": "success", "session_id": "sess-1"},
    ],
)
def test_a_result_never_ends_the_turn_through_on_message(
    result: ClaudeResultMessage | dict[str, object],
) -> None:
    """Only ``finish_turn`` ends a turn, so its caller always decides ``interrupted``."""
    normalizer = ClaudeNormalizer()
    normalizer.set_session("sess-1")
    turn_id = uuid4()
    normalizer.begin_turn(turn_id)
    with pytest.raises(DomainError, match="finish_turn") as rejected:
        normalizer.on_message(result)  # pyrefly: ignore[bad-argument-type]
    assert rejected.value.code is ErrorCode.INVALID_STATE
    assert normalizer.active_turn_id == turn_id
