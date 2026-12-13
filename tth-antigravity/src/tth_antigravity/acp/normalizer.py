"""Antigravity ACP native → canonical HarnessEvent normalization."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from typing import Any, cast
from uuid import UUID

from tth_types.enums import FileOperation
from tth_types.events import (
    AssistantMessageCompletedPayload,
    HarnessEvent,
    TurnFailedPayload,
)
from tth_types.harness import (
    ApprovalAction,
    CommandApprovalAction,
    FileApprovalAction,
    NetworkApprovalAction,
)
from tth_types.turn_failures import PROVIDER_ERROR, provider_failure_code
from tth_types.usage import input_with_cache_reads

from tth_antigravity.acp.base_normalizer import (
    BaseAcpSessionNormalizer,
    ToolCallState,
    _as_dict,
    _as_list,
    _as_str,
    _optional_int,
)
from tth_antigravity.acp.tool_calls import McpToolNameNormalizer


class AcpSessionNormalizer(BaseAcpSessionNormalizer):
    """Antigravity ACP normalizer: agy tool names, cumulative output, usage, and banners."""

    def __init__(self) -> None:
        super().__init__()
        self._mcp_tools = McpToolNameNormalizer()

    def set_mcp_servers(self, server_names: Iterable[str]) -> None:
        """Register configured MCP server names so agy's ``mcp_<server>_<tool>``
        names normalize to canonical ``mcp__<server>__<tool>``."""
        self._mcp_tools = McpToolNameNormalizer.from_servers(server_names)

    def _ignore_outside_turn(self, kind: str) -> bool:
        # agy 1.5 reports the context window as soon as a session exists, and
        # again after a turn ends; with no turn there is nothing to attribute.
        return kind == "usage_update"

    def _tool_name(self, payload: dict[str, Any], *, include_kind: bool = True) -> str:
        # agy names its tool (``run_command``, ``write_file``) next to an ACP
        # title that is a summary (the command line, "File notes.txt").
        raw = (
            payload.get("name")
            or payload.get("title")
            or (payload.get("kind") if include_kind else None)
        )
        return self._mcp_tools.normalize(str(raw or "tool"))

    def _decode_tool_content(self, content: object) -> str:
        return _tool_content_text(content)

    def _apply_tool_output(
        self,
        events: list[HarnessEvent],
        turn_id: UUID,
        state: ToolCallState,
        content: str,
    ) -> None:
        # An ACP tool_call_update's content replaces the call's content, so
        # each one carries the whole output so far; only what extends the
        # output already reported is a delta.
        prev = state.output
        state.output = content
        self._emit_tool_delta(events, turn_id, state, content[_overlap(prev, content) :])

    def _flush_tool_output(
        self,
        events: list[HarnessEvent],
        turn_id: UUID,
        state: ToolCallState,
    ) -> None:
        self._emit_tool_delta(events, turn_id, state, None)

    def _normalize_usage_input_tokens(
        self, input_tokens: int | None, cached_input_tokens: int | None
    ) -> int | None:
        # agy's input leaves out the input read from cache, which it reports on
        # its own (input, cache reads and output add up to its total), so the
        # cache reads are added back to make the canonical input.
        return input_with_cache_reads(input_tokens, cached_input_tokens)

    def _permission_summary(
        self, params: dict[str, Any], tool_call: dict[str, Any] | None
    ) -> str | None:
        summary = super()._permission_summary(params, tool_call)
        if summary is not None:
            return summary
        title = tool_call.get("title") if tool_call is not None else None
        return _as_str(title) or None

    def _normalize_harness_approval_action(
        self,
        tool_call: dict[str, Any],
        input_map: dict[str, Any] | None,
    ) -> ApprovalAction | None:
        tool_name = tool_call.get("name")
        if tool_name in _NETWORK_TOOLS:
            return NetworkApprovalAction()
        if input_map is not None:
            # agy's run_command input: one shell command line.
            command_line = input_map.get("CommandLine")
            if isinstance(command_line, str) and command_line:
                return CommandApprovalAction.from_shell_line(command_line)
            file_operation = _FILE_TOOL_OPERATIONS.get(str(tool_name))
            file_path = input_map.get("Path")
            if file_operation is not None and isinstance(file_path, str) and file_path:
                return FileApprovalAction(path=file_path, operation=FileOperation(file_operation))
        return None

    def _detect_completed_turn_failure(
        self, turn_id: UUID, completed: AssistantMessageCompletedPayload | None
    ) -> TurnFailedPayload | None:
        if completed is None:
            return None
        return _agy_request_failure(turn_id, completed.text)


# agy tools whose input is a URL or a web query: approving one grants network use.
_NETWORK_TOOLS: frozenset[str] = frozenset({"read_url_content", "search_web"})

# agy file tools whose operation is unambiguous from the tool alone. ``write_file``
# both creates and overwrites, so it carries no typed action and is resolved by hand.
_FILE_TOOL_OPERATIONS: dict[str, str] = {
    "view_file": "read",
    "edit_file": "modify",
    "delete_file": "delete",
}


def _overlap(reported: str, current: str) -> int:
    """How much of ``current`` repeats the end of what was ``reported``.

    The whole of ``reported`` when ``current`` extends it; otherwise the longest
    suffix of ``reported`` that ``current`` starts with, so output whose head
    was trimmed is not reported twice.
    """
    if current.startswith(reported):
        return len(reported)
    # Longest prefix of ``current`` that is a suffix of ``reported``: the
    # prefix function of current + separator + the end of reported.
    window = reported[-len(current) :]
    joined = current + "\0" + window
    border = [0] * len(joined)
    for index in range(1, len(joined)):
        k = border[index - 1]
        while k and joined[index] != joined[k]:
            k = border[k - 1]
        if joined[index] == joined[k]:
            k += 1
        border[index] = k
    return border[-1]


def _tool_content_text(content: object) -> str:
    """Text of a tool update's ``content``: a string, or ACP content blocks.

    agy reports command output as ``[{"type": "content", "content": {"type":
    "text", "text": ...}}]`` and file edits as ``{"type": "diff", ...}`` blocks,
    which carry no output text.
    """
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for block_obj in _as_list(content):
        block = _as_dict(block_obj)
        if block is None:
            continue
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            parts.append(cast(str, block["text"]))
            continue
        inner = _as_dict(block.get("content"))
        if block.get("type") == "content" and inner is not None:
            text = inner.get("text")
            if inner.get("type") == "text" and isinstance(text, str):
                parts.append(text)
    return "".join(parts)


# agy's ACP provider-failure banner, emitted as an agent_message_chunk before end_turn.
_AGY_REQUEST_FAILED_RE = re.compile(r"\A⚠\s*request failed(?:\s*\(code (\d+)\))?:\s*(.+)\Z")


def _agy_request_failure(turn_id: UUID, text: str) -> TurnFailedPayload | None:
    """Detect an agy provider failure emitted as a standalone or trailing message banner.

    When an upstream model request fails (for example HTTP 429), ``agy``
    streams ``⚠ request failed (code <status>): <detail>`` as an
    ``agent_message_chunk`` and resolves ``session/prompt`` with
    ``stopReason: "end_turn"`` instead of a JSON-RPC error. ``text`` is the
    already-redacted completed assistant message.
    """
    stripped = text.strip()
    if not stripped:
        return None
    candidate = stripped.rsplit("\n", 1)[-1].strip()
    match = _AGY_REQUEST_FAILED_RE.match(candidate)
    if match is None:
        return None
    code = int(match.group(1)) if match.group(1) is not None else None
    body = match.group(2).strip()
    detail: object = None
    if body.startswith(("{", "[")):
        try:
            detail = json.loads(body)
        except ValueError:
            detail = None
    error_code = provider_failure_code(
        candidate,
        detail=detail,
        http_status=code,
        otherwise=PROVIDER_ERROR,
    )
    return TurnFailedPayload(turn_id=turn_id, error_code=error_code, message=candidate)


__all__ = ["AcpSessionNormalizer", "_optional_int"]
