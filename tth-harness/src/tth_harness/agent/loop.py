"""Turn execution loop for ``tth-harness`` (both ``code`` and ``model`` modes)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from uuid import UUID, uuid4

import httpx
from tth_types.enums import ErrorCode, ToolOutcome
from tth_types.errors import DomainError
from tth_types.events import (
    AssistantMessageCompletedPayload,
    AssistantMessageDeltaPayload,
    AssistantMessageStartedPayload,
    HarnessEvent,
    InteractionRequestedPayload,
    ReasoningCompletedPayload,
    ReasoningDeltaPayload,
    ReasoningStartedPayload,
    ToolCompletedPayload,
    ToolFailedPayload,
    ToolRequestedPayload,
    ToolStartedPayload,
    TurnCompletedPayload,
    TurnFailedPayload,
    TurnInterruptedPayload,
    TurnStartedPayload,
    UsageUpdatedPayload,
)
from tth_types.harness import InteractionAnswer, limit_tool_output_tail

from tth_harness.agent.mcp_bridge import McpBridge
from tth_harness.agent.tools import BUILTIN_TOOL_DEFINITIONS, ToolExecutor
from tth_harness.providers.base import (
    ChatMessage,
    CompletionFinished,
    ModelProvider,
    ReasoningDelta,
    TextDelta,
    ToolCall,
    ToolDefinition,
    UsageDelta,
)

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


async def run_turn(
    *,
    client: httpx.AsyncClient,
    provider: ModelProvider,
    raw_model: str,
    mode: str,
    effort: str | None,
    service_tier: str | None,
    turn_id: UUID,
    command_id: UUID | None,
    prompt: str,
    messages: list[ChatMessage],
    working_directory: Path,
    tool_executor: ToolExecutor | None,
    mcp_bridge: McpBridge | None,
    steer_queue: asyncio.Queue[str],
    emit: EmitEvent,
    on_save: Callable[[], None],
) -> None:
    """Execute one turn, streaming canonical TTH events and mutating ``messages`` in place."""
    emit(TurnStartedPayload(turn_id=turn_id, command_id=command_id))

    if mode == "code" and not any(m.role == "system" for m in messages):
        messages.insert(
            0, ChatMessage(role="system", content=code_mode_system_prompt(working_directory))
        )
    messages.append(ChatMessage(role="user", content=prompt))

    tools: list[ToolDefinition] = []
    if mode == "code":
        tools.extend(BUILTIN_TOOL_DEFINITIONS)
        if mcp_bridge is not None:
            tools.extend(mcp_bridge.definitions)

    total_input: int | None = None
    total_output: int | None = None
    total_tokens: int | None = None
    total_cached: int | None = None
    emitted_assistant_message = False

    try:
        max_steps = MAX_TOOL_ITERATIONS if mode == "code" else 1
        completed_cleanly = False
        for _iteration in range(max_steps):
            text_parts: list[str] = []
            reasoning_parts: list[str] = []
            message_id: UUID | None = None
            reasoning_id: UUID | None = None
            text_seq = 0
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
                    if reasoning_id is None:
                        reasoning_id = uuid4()
                        emit(ReasoningStartedPayload(turn_id=turn_id, reasoning_id=reasoning_id))
                    reasoning_parts.append(event.text)
                    emit(
                        ReasoningDeltaPayload(
                            turn_id=turn_id, reasoning_id=reasoning_id, text=event.text
                        )
                    )
                elif isinstance(event, TextDelta):
                    if reasoning_id is not None:
                        emit(
                            ReasoningCompletedPayload(
                                turn_id=turn_id,
                                reasoning_id=reasoning_id,
                                text="".join(reasoning_parts),
                            )
                        )
                        reasoning_id = None
                        reasoning_parts.clear()
                    if message_id is None:
                        message_id = uuid4()
                        emit(AssistantMessageStartedPayload(turn_id=turn_id, message_id=message_id))
                    text_seq += 1
                    text_parts.append(event.text)
                    emit(
                        AssistantMessageDeltaPayload(
                            turn_id=turn_id,
                            message_id=message_id,
                            sequence=text_seq,
                            text=event.text,
                        )
                    )
                elif isinstance(event, UsageDelta):
                    total_input = _add_opt(total_input, event.input_tokens)
                    total_output = _add_opt(total_output, event.output_tokens)
                    total_tokens = _add_opt(total_tokens, event.total_tokens)
                    total_cached = _add_opt(total_cached, event.cached_input_tokens)
                    emit(
                        UsageUpdatedPayload(
                            turn_id=turn_id,
                            input_tokens=total_input,
                            output_tokens=total_output,
                            total_tokens=total_tokens,
                            cached_input_tokens=total_cached,
                        )
                    )
                elif isinstance(event, CompletionFinished):
                    finished = event

            if reasoning_id is not None:
                emit(
                    ReasoningCompletedPayload(
                        turn_id=turn_id,
                        reasoning_id=reasoning_id,
                        text="".join(reasoning_parts),
                    )
                )

            full_text = "".join(text_parts)
            reported_model = f"{provider.id}/{finished.model or raw_model}"
            if message_id is not None:
                emitted_assistant_message = True
                emit(
                    AssistantMessageCompletedPayload(
                        turn_id=turn_id,
                        message_id=message_id,
                        text=full_text,
                        model=reported_model,
                    )
                )

            messages.append(
                ChatMessage(
                    role="assistant",
                    content=full_text,
                    tool_calls=finished.tool_calls,
                )
            )
            on_save()

            if not finished.tool_calls or mode != "code":
                if mode == "code":
                    steered = _drain_steer_queue(steer_queue)
                    if steered:
                        messages.append(ChatMessage(role="user", content=steered))
                        continue
                completed_cleanly = True
                break

            for tc in finished.tool_calls:
                result_text = await _execute_tool_call(
                    turn_id=turn_id,
                    tool_call=tc,
                    client=client,
                    tool_executor=tool_executor,
                    mcp_bridge=mcp_bridge,
                    emit=emit,
                )
                messages.append(
                    ChatMessage(
                        role="tool",
                        content=result_text,
                        tool_call_id=tc.id,
                        name=tc.name,
                    )
                )

            steered = _drain_steer_queue(steer_queue)
            if steered:
                messages.append(ChatMessage(role="user", content=steered))
            on_save()

        on_save()
        if not completed_cleanly:
            emit(
                TurnFailedPayload(
                    turn_id=turn_id,
                    error_code=ErrorCode.PROTOCOL_ERROR.value,
                    message=f"Turn exceeded maximum tool iterations ({MAX_TOOL_ITERATIONS}).",
                )
            )
            return
        emit(
            TurnCompletedPayload(
                turn_id=turn_id,
                has_assistant_message=emitted_assistant_message,
            )
        )
    except asyncio.CancelledError:
        if tool_executor is not None:
            tool_executor.terminate_processes()
        on_save()
        emit(TurnInterruptedPayload(turn_id=turn_id, reason="interrupted"))
    except DomainError as exc:
        on_save()
        emit(
            TurnFailedPayload(
                turn_id=turn_id,
                error_code=exc.code.value,
                message=exc.message,
            )
        )
    except Exception as exc:
        on_save()
        emit(
            TurnFailedPayload(
                turn_id=turn_id,
                error_code=ErrorCode.PROTOCOL_ERROR.value,
                message=str(exc) or type(exc).__name__,
            )
        )


async def _execute_tool_call(
    *,
    turn_id: UUID,
    tool_call: ToolCall,
    client: httpx.AsyncClient,
    tool_executor: ToolExecutor | None,
    mcp_bridge: McpBridge | None,
    emit: EmitEvent,
) -> str:
    tool_id = uuid4()
    emit(
        ToolRequestedPayload(
            turn_id=turn_id,
            tool_id=tool_id,
            tool_name=tool_call.name,
            arguments=tool_call.arguments,
        )
    )
    emit(ToolStartedPayload(turn_id=turn_id, tool_id=tool_id, tool_name=tool_call.name))

    if tool_call.parse_error is not None:
        emit(
            ToolFailedPayload(
                turn_id=turn_id,
                tool_id=tool_id,
                tool_name=tool_call.name,
                message=tool_call.parse_error,
            )
        )
        return f"Error parsing tool arguments: {tool_call.parse_error}"

    if mcp_bridge is not None and mcp_bridge.has_tool(tool_call.name):
        ok, output = await mcp_bridge.call_tool(client, tool_call.name, tool_call.arguments)
        outcome = ToolOutcome.SUCCESS if ok else ToolOutcome.FAILURE
        emit(
            ToolCompletedPayload(
                turn_id=turn_id,
                tool_id=tool_id,
                tool_name=tool_call.name,
                outcome=outcome,
                output_tail=limit_tool_output_tail(output),
            )
        )
        return output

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

    result = await tool_executor.execute(
        turn_id=turn_id, name=tool_call.name, arguments=tool_call.arguments
    )
    emit(
        ToolCompletedPayload(
            turn_id=turn_id,
            tool_id=tool_id,
            tool_name=tool_call.name,
            outcome=result.outcome,
            exit_status=result.exit_status,
            output_tail=limit_tool_output_tail(result.output),
        )
    )
    return result.output


def _drain_steer_queue(queue: asyncio.Queue[str]) -> str:
    items: list[str] = []
    while True:
        try:
            items.append(queue.get_nowait())
        except asyncio.QueueEmpty:
            break
    return "\n\n".join(items)


def _add_opt(current: int | None, delta: int | None) -> int | None:
    if delta is None:
        return current
    return (current or 0) + delta
