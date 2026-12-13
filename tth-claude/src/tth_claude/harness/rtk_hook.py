"""RTK rewrite hook for the Claude SDK ``PreToolUse`` event.

RTK (https://github.com/rtk-ai/rtk) rewrites Bash commands to ``rtk <cmd>``
so the model reads trimmed output. The split runs with ``setting_sources=[]``
so the usual settings.json hook never loads; shell out to the same hook
processor in-process instead. Missing RTK leaves commands unchanged. The
project command guard fails closed when the gateway is unavailable.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import sys
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from tth_claude.shared.command_check import command_allowed

logger = logging.getLogger(__name__)

PermissionMode = Literal["default", "acceptEdits", "plan", "bypassPermissions"]

RTK_HOOK_TIMEOUT_SECONDS = 2.0

# The tools ``acceptEdits`` auto-accepts inside the working directories.
FILE_EDIT_TOOLS = frozenset({"Edit", "MultiEdit", "NotebookEdit", "Write"})

# What ``plan`` mode leaves the model: tools that read or ask, never change.
# ``ExitPlanMode`` is denied too: the harness's mode is its configuration.
PLAN_MODE_TOOLS = frozenset(
    {"Read", "Glob", "Grep", "LS", "NotebookRead", "WebFetch", "WebSearch", "TodoWrite"}
    | {"AskUserQuestion"}
)


async def rtk_updated_input(tool_input: dict[str, Any]) -> dict[str, Any] | None:
    """The Bash tool input rewritten by ``rtk hook claude``, or None when unchanged."""
    payload = json.dumps(
        {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": tool_input}
    ).encode()
    try:
        process = await asyncio.create_subprocess_exec(
            "rtk",
            "hook",
            "claude",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            # Its own process group, so a timeout kills whatever rtk started too.
            start_new_session=sys.platform != "win32",
        )
    except OSError as exc:
        logger.debug("rtk unavailable; running Bash commands unmodified: %s", exc)
        return None
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(payload), RTK_HOOK_TIMEOUT_SECONDS)
    except TimeoutError:
        logger.warning(
            "rtk hook timed out after %.1fs; passing command through", RTK_HOOK_TIMEOUT_SECONDS
        )
        with contextlib.suppress(ProcessLookupError):
            if sys.platform == "win32":
                process.kill()
            else:
                # wait() returns only once the pipes close, and a child of rtk
                # still holds them: killing rtk alone waits out that child.
                os.killpg(process.pid, signal.SIGKILL)
        await process.wait()
        return None
    if process.returncode != 0 or not stdout.strip():
        return None
    try:
        parsed = json.loads(stdout)
    except ValueError:
        logger.debug("rtk hook returned non-JSON output; passing command through")
        return None
    if not isinstance(parsed, dict):
        return None
    specific = parsed.get("hookSpecificOutput")
    updated = specific.get("updatedInput") if isinstance(specific, dict) else None
    return updated if isinstance(updated, dict) else None


def build_pre_tool_use_hook(
    *,
    permission_mode: PermissionMode = "default",
    sandbox_policy: bool = False,
    cwd: str = "/",
    turn_active: Callable[[], bool] | None = None,
) -> Callable[..., Awaitable[dict[str, Any]]]:
    """SDK ``PreToolUse`` hook: RTK-rewrite Bash and enforce the permission mode.

    A forced ask skips the CLI's own permission check, mode included, so under
    ``acceptEdits`` file edits are left to that check: it accepts them inside
    the working directories and still asks, through ``can_use_tool``, elsewhere.
    Under ``plan`` the hook enforces the mode itself: every tool outside
    ``PLAN_MODE_TOOLS`` is denied without asking, MCP tools included. Under
    ``bypassPermissions`` (yolo) the hook only rewrites Bash and enforces the
    project command guard.

    While ``turn_active`` reports no turn, every tool is denied, in every
    mode: the CLI calls ``can_use_tool`` for neither yolo's tools nor
    ``acceptEdits``' file edits, so only the hook sees a tool of a native turn
    the CLI runs for a leftover steer.
    """

    async def _pre_tool_use(
        input_data: dict[str, Any],
        tool_use_id: str | None,
        context: Any,
    ) -> dict[str, Any]:
        del tool_use_id, context
        output: dict[str, Any] = {"hookEventName": "PreToolUse"}
        if turn_active is not None and not turn_active():
            output["permissionDecision"] = "deny"
            output["permissionDecisionReason"] = "No turn is running; this tool call is not run."
            return {"hookSpecificOutput": output}
        tool_name = input_data.get("tool_name")
        if permission_mode == "plan" and tool_name not in PLAN_MODE_TOOLS:
            output["permissionDecision"] = "deny"
            output["permissionDecisionReason"] = (
                "Plan mode: this harness only reads and plans; it does not run commands "
                "or change files."
            )
            return {"hookSpecificOutput": output}
        if permission_mode != "bypassPermissions" and not (
            permission_mode == "acceptEdits" and tool_name in FILE_EDIT_TOOLS
        ):
            # Keep tool execution on the can_use_tool → answer_interaction path.
            output["permissionDecision"] = "ask"
        if tool_name == "Bash":
            tool_input = input_data.get("tool_input")
            if isinstance(tool_input, dict):
                updated = await rtk_updated_input(tool_input)
                if updated is not None:
                    output["updatedInput"] = updated
                effective = updated if updated is not None else tool_input
                command = effective.get("command")
                if sandbox_policy and (
                    not isinstance(command, str)
                    or not await asyncio.to_thread(command_allowed, command, cwd)
                ):
                    output["permissionDecision"] = "deny"
                    output["permissionDecisionReason"] = (
                        "The project command guard denied this command."
                    )
        return {"hookSpecificOutput": output}

    return _pre_tool_use
