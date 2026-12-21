"""Turn execution loop for ``tth-harness`` (both ``code`` and ``model`` modes)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from uuid import UUID, uuid4

import httpx
from tth_types.enums import ErrorCode, ToolOutcome
from tth_types.errors import DomainError
from tth_types.events import (
    HarnessEvent,
    InteractionRequestedPayload,
    ToolCompletedPayload,
    ToolFailedPayload,
    ToolRequestedPayload,
    ToolStartedPayload,
    TurnCompletedPayload,
    TurnFailedPayload,
    TurnInterruptedPayload,
)
from tth_types.harness import InteractionAnswer, limit_tool_output_tail
from tth_types.usage import TurnUsage

from tth_harness.agent.mcp_bridge import McpBridge
from tth_harness.agent.tools import BUILTIN_TOOL_DEFINITIONS, ToolExecutor
from tth_harness.providers.base import (
    ChatMessage,
    CompletionFinished,
    ModelProvider,
    ProviderError,
    ReasoningDelta,
    TextDelta,
    ToolCall,
    ToolDefinition,
    UsageDelta,
)
from tth_harness.shared.redaction import redact, redact_value
from tth_harness.shared.streamed_text import StreamedMessage, StreamedReasoning

MAX_TOOL_ITERATIONS = 64

EmitEvent = Callable[[HarnessEvent], None]
RequestInteraction = Callable[[InteractionRequestedPayload], Awaitable[InteractionAnswer]]


def code_mode_system_prompt(working_directory: Path) -> str:
    return (
        "You are a capable coding agent operating inside a sandboxed workspace.\n"
        f"Working directory: {working_directory}\n"
        "Use the provided tools to inspect files, make targeted edits, search the codebase, "
        "and run verification commands when needed. Be accurate, concise, and avoid fabricating "
        "file contents or command outputs."
    )


def repair_transcript(
    messages: list[ChatMessage],
    *,
    closing_note: str,
    pending_tool_calls: Sequence[ToolCall] = (),
    turn_start: int = 0,
    committed_any_step: bool = True,
) -> None:
    """Keep ``messages`` protocol-valid on turn exit and after reloading persisted state."""
    for tc in pending_tool_calls:
        messages.append(
            ChatMessage(
                role="tool",
                content=closing_note,
                tool_call_id=tc.id,
                name=tc.name,
            )
        )
    if not committed_any_step:
        del messages[turn_start:]
        return
    # Drop any trailing unanswered user message (e.g. a steer whose provider
    # call failed or returned an empty completion, or a crash before any reply).
    while len(messages) > turn_start and messages[-1].role == "user":
        messages.pop()
    # Close any trailing assistant(tool_calls=...) whose tool results were only
    # partially persisted (e.g. after a mid-turn crash before session resume).
    tail = len(messages)
    fulfilled_ids: set[str] = set()
    while tail > turn_start and messages[tail - 1].role == "tool":
        tool_call_id = messages[tail - 1].tool_call_id
        if tool_call_id:
            fulfilled_ids.add(tool_call_id)
        tail -= 1
    if (
        tail > turn_start
        and messages[tail - 1].role == "assistant"
        and messages[tail - 1].tool_calls
    ):
        for tc in messages[tail - 1].tool_calls:
            if tc.id not in fulfilled_ids:
                messages.append(
                    ChatMessage(
                        role="tool",
                        content=closing_note,
                        tool_call_id=tc.id,
                        name=tc.name,
                    )
                )
    # Strict role-alternation providers (llama.cpp Jinja templates, Gemini)
    # reject a ``tool`` message followed directly by a new ``user`` turn.
    if len(messages) > turn_start and messages[-1].role == "tool":
        messages.append(ChatMessage(role="assistant", content=closing_note))


async def run_turn(
    *,
    client: httpx.AsyncClient,
    provider: ModelProvider,
    raw_model: str,
    mode: str,
    effort: str | None,
    service_tier: str | None,
    turn_id: UUID,
    prompt: str,
    messages: list[ChatMessage],
    working_directory: Path,
    tool_executor: ToolExecutor | None,
    mcp_bridge: McpBridge | None,
    steer_queue: asyncio.Queue[str],
    emit: EmitEvent,
    on_save: Callable[[], None],
    redaction_patterns: Sequence[str] = (),
) -> None:
    """Execute one turn, streaming canonical TTH events and mutating ``messages`` in place."""
    patterns = tuple(redaction_patterns)

    if mode == "code" and not any(m.role == "system" for m in messages):
        messages.insert(
            0, ChatMessage(role="system", content=code_mode_system_prompt(working_directory))
        )
    turn_start = len(messages)
    messages.append(ChatMessage(role="user", content=prompt))

    tools: list[ToolDefinition] = []
    if mode == "code":
        tools.extend(BUILTIN_TOOL_DEFINITIONS)
        if mcp_bridge is not None:
            tools.extend(mcp_bridge.definitions)

    turn_usage = TurnUsage()
    emitted_assistant_message = False
    committed_any_step = False
    pending_tool_calls: list[ToolCall] = []
    streamed_message: StreamedMessage | None = None
    streamed_reasoning: StreamedReasoning | None = None
    iteration_text_parts: list[str] = []
    reported_model = f"{provider.id}/{raw_model}"

    def emit_all(events: Sequence[HarnessEvent]) -> None:
        for ev in events:
            emit(ev)

    def close_streamed_reasoning() -> None:
        nonlocal streamed_reasoning
        if streamed_reasoning is not None:
            emit_all(streamed_reasoning.complete())
            streamed_reasoning = None

    def close_streamed_message() -> None:
        nonlocal streamed_message, emitted_assistant_message
        if streamed_message is not None:
            streamed_message.model = reported_model
            emit_all(streamed_message.complete())
            emitted_assistant_message = True
            if streamed_message.text:
                iteration_text_parts.append(streamed_message.text)
            streamed_message = None

    def close_open_streams() -> str:
        close_streamed_reasoning()
        close_streamed_message()
        full_text = "\n\n".join(iteration_text_parts)
        iteration_text_parts.clear()
        return full_text

    def finalize_transcript(closing_note: str) -> None:
        """Keep ``messages`` protocol-valid at every turn exit."""
        repair_transcript(
            messages,
            closing_note=closing_note,
            pending_tool_calls=pending_tool_calls,
            turn_start=turn_start,
            committed_any_step=committed_any_step,
        )
        pending_tool_calls.clear()

    try:
        max_steps = MAX_TOOL_ITERATIONS if mode == "code" else 1
        completed_cleanly = False
        for _iteration in range(max_steps):
            streamed_message = None
            streamed_reasoning = None
            iteration_text_parts = []
            reported_model = f"{provider.id}/{raw_model}"
            finished = CompletionFinished()

            async for event in provider.stream_completion(
                client,
                model=raw_model,
                messages=messages,
                tools=tools,
                effort=effort,
                service_tier=service_tier,
            ):
                if isinstance(event, ReasoningDelta):
                    close_streamed_message()
                    if streamed_reasoning is None:
                        streamed_reasoning = StreamedReasoning(turn_id, uuid4(), patterns)
                    emit_all(streamed_reasoning.feed(event.text))
                elif isinstance(event, TextDelta):
                    close_streamed_reasoning()
                    if streamed_message is None:
                        streamed_message = StreamedMessage(turn_id, uuid4(), patterns)
                    emit_all(streamed_message.feed(event.text))
                elif isinstance(event, UsageDelta):
                    emit_all(
                        turn_usage.add(
                            turn_id,
                            input_tokens=event.input_tokens,
                            output_tokens=event.output_tokens,
                            total_tokens=event.total_tokens,
                            cached_input_tokens=event.cached_input_tokens,
                        )
                    )
                elif isinstance(event, CompletionFinished):
                    finished = event
                    if finished.model:
                        reported_model = f"{provider.id}/{finished.model}"

            full_text = close_open_streams()

            has_tool_calls = bool(finished.tool_calls) and mode == "code"
            if full_text or has_tool_calls:
                messages.append(
                    ChatMessage(
                        role="assistant",
                        content=full_text,
                        tool_calls=finished.tool_calls if has_tool_calls else (),
                    )
                )
                committed_any_step = True

            if not has_tool_calls:
                if mode == "code":
                    steered = _drain_steer_queue(steer_queue)
                    if steered:
                        _append_steer(messages, steered)
                        continue
                completed_cleanly = True
                break

            pending_tool_calls = list(finished.tool_calls)
            while pending_tool_calls:
                tc = pending_tool_calls[0]
                result_text = await _execute_tool_call(
                    turn_id=turn_id,
                    tool_call=tc,
                    client=client,
                    tool_executor=tool_executor,
                    mcp_bridge=mcp_bridge,
                    emit=emit,
                    redaction_patterns=patterns,
                )
                messages.append(
                    ChatMessage(
                        role="tool",
                        content=result_text,
                        tool_call_id=tc.id,
                        name=tc.name,
                    )
                )
                pending_tool_calls.pop(0)

            on_save()
            steered = _drain_steer_queue(steer_queue)
            if steered:
                _append_steer(messages, steered)

        if not completed_cleanly:
            finalize_transcript("Turn exceeded maximum tool iterations.")
            on_save()
            emit(
                TurnFailedPayload(
                    turn_id=turn_id,
                    error_code=ErrorCode.PROTOCOL_ERROR.value,
                    message=f"Turn exceeded maximum tool iterations ({MAX_TOOL_ITERATIONS}).",
                )
            )
            return
        finalize_transcript("Turn completed.")
        on_save()
        emit(
            TurnCompletedPayload(
                turn_id=turn_id,
                has_assistant_message=emitted_assistant_message,
            )
        )
    except asyncio.CancelledError:
        if tool_executor is not None:
            tool_executor.terminate_processes()
        close_open_streams()
        finalize_transcript("Tool execution interrupted.")
        on_save()
        emit(TurnInterruptedPayload(turn_id=turn_id, reason="interrupted"))
    except ProviderError as exc:
        close_open_streams()
        finalize_transcript("Tool execution aborted due to error.")
        on_save()
        emit(
            TurnFailedPayload(
                turn_id=turn_id,
                error_code=exc.code,
                message=redact(exc.message, patterns),
            )
        )
    except DomainError as exc:
        close_open_streams()
        finalize_transcript("Tool execution aborted due to error.")
        on_save()
        emit(
            TurnFailedPayload(
                turn_id=turn_id,
                error_code=exc.code.value,
                message=redact(exc.message, patterns),
            )
        )
    except Exception as exc:
        close_open_streams()
        finalize_transcript("Tool execution aborted due to error.")
        on_save()
        emit(
            TurnFailedPayload(
                turn_id=turn_id,
                error_code=ErrorCode.PROTOCOL_ERROR.value,
                message=redact(str(exc) or type(exc).__name__, patterns),
            )
        )
    finally:
        _drain_steer_queue(steer_queue)


async def _execute_tool_call(
    *,
    turn_id: UUID,
    tool_call: ToolCall,
    client: httpx.AsyncClient,
    tool_executor: ToolExecutor | None,
    mcp_bridge: McpBridge | None,
    emit: EmitEvent,
    redaction_patterns: Sequence[str] = (),
) -> str:
    tool_id = uuid4()
    emit(
        ToolRequestedPayload(
            turn_id=turn_id,
            tool_id=tool_id,
            tool_name=tool_call.name,
            arguments=redact_value(tool_call.arguments, redaction_patterns),
        )
    )
    emit(ToolStartedPayload(turn_id=turn_id, tool_id=tool_id, tool_name=tool_call.name))

    if tool_call.parse_error is not None:
        emit(
            ToolFailedPayload(
                turn_id=turn_id,
                tool_id=tool_id,
                tool_name=tool_call.name,
                message=redact(tool_call.parse_error, redaction_patterns),
            )
        )
        return f"Error parsing tool arguments: {tool_call.parse_error}"

    if tool_executor is None:
        message = "Tools are disabled in this mode."
        emit(
            ToolFailedPayload(
                turn_id=turn_id,
                tool_id=tool_id,
                tool_name=tool_call.name,
                message=message,
            )
        )
        return message

    try:
        if mcp_bridge is not None and mcp_bridge.has_tool(tool_call.name):
            approval_name = mcp_bridge.approval_tool_name(tool_call.name)
            approved = await tool_executor.require_mcp_approval(
                turn_id=turn_id,
                tool_name=approval_name,
                summary=f"Call MCP tool {approval_name}",
                redaction_patterns=redaction_patterns,
            )
            if not approved:
                message = "Permission denied to call MCP tool."
                emit(
                    ToolCompletedPayload(
                        turn_id=turn_id,
                        tool_id=tool_id,
                        tool_name=tool_call.name,
                        outcome=ToolOutcome.CANCELLED,
                        output_tail=message,
                    )
                )
                return message
            ok, output = await mcp_bridge.call_tool(client, tool_call.name, tool_call.arguments)
            outcome = ToolOutcome.SUCCESS if ok else ToolOutcome.FAILURE
            emit(
                ToolCompletedPayload(
                    turn_id=turn_id,
                    tool_id=tool_id,
                    tool_name=tool_call.name,
                    outcome=outcome,
                    output_tail=limit_tool_output_tail(redact(output, redaction_patterns)),
                )
            )
            return output

        result = await tool_executor.execute(
            turn_id=turn_id,
            name=tool_call.name,
            arguments=tool_call.arguments,
            redaction_patterns=redaction_patterns,
        )
    except asyncio.CancelledError:
        emit(
            ToolCompletedPayload(
                turn_id=turn_id,
                tool_id=tool_id,
                tool_name=tool_call.name,
                outcome=ToolOutcome.CANCELLED,
                output_tail="Tool execution interrupted.",
            )
        )
        raise
    except Exception as exc:
        emit(
            ToolFailedPayload(
                turn_id=turn_id,
                tool_id=tool_id,
                tool_name=tool_call.name,
                message=redact(str(exc) or type(exc).__name__, redaction_patterns),
            )
        )
        raise
    emit(
        ToolCompletedPayload(
            turn_id=turn_id,
            tool_id=tool_id,
            tool_name=tool_call.name,
            outcome=result.outcome,
            exit_status=result.exit_status,
            output_tail=limit_tool_output_tail(redact(result.output, redaction_patterns)),
        )
    )
    return result.output


def _append_steer(messages: list[ChatMessage], steered: str) -> None:
    """Append a mid-turn user steer while preserving strict role alternation."""
    if messages and messages[-1].role == "user":
        prior = messages[-1].content
        messages[-1] = ChatMessage(
            role="user",
            content=f"{prior}\n\n{steered}" if prior else steered,
        )
        return
    if messages and messages[-1].role == "tool":
        messages.append(
            ChatMessage(
                role="assistant",
                content="Acknowledging tool results before handling user update.",
            )
        )
    messages.append(ChatMessage(role="user", content=steered))


def _drain_steer_queue(queue: asyncio.Queue[str]) -> str:
    items: list[str] = []
    while True:
        try:
            items.append(queue.get_nowait())
        except asyncio.QueueEmpty:
            break
    return "\n\n".join(items)
