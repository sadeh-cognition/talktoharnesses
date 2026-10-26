"""Grok ``PreToolUse`` hook: the project command guard, before a shell command runs.

Grok runs some shell commands without asking (its safe commands, and commands
its own sandbox confines), so a guard that only sees approvals never sees
them. The sandbox image registers this hook in the root-owned
``/etc/grok/managed_config.toml``, whose hooks Grok enforces. It asks the
proxy's command check about every shell command and denies a blocked one;
otherwise it states no opinion, leaving the call to Grok's permission flow.
Grok runs a hook that fails as if it allowed the call, so every failure here
is a deny, sent with exit status 2, which Grok never reads as an allow.

Outside a policy sandbox there is no project policy to enforce, and the hook
defers. A policy sandbox is told apart by the gateway's CA certificate the
proxy mounts read-only, not by ``TTH_COMMAND_CHECK_URL`` alone: Grok decides
what environment its hooks get, so a hook that lost the URL would otherwise
defer on every command. In a policy sandbox a hook without the URL denies.
The adapter refuses a policy session that lacks the URL or the hook
(``_require_command_guard``), so no policy session runs unguarded.

This module sits outside ``tth_grok.harness`` so that each shell command only
starts an interpreter, not the adapter, and imports nothing but the stdlib and
``tth_grok.shared.command_check``.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tth_grok.shared.command_check import command_allowed, command_check_url

DENIED = "The project command guard denied this command."
# Grok cuts a tool input past 128 KiB and marks it truncated; the cut command
# hides its end, so the guard cannot check it, and the model needs another way.
TOO_LONG = (
    "This command is too long for the project command guard to check. "
    "Write long content to a file with the file editing tool, then run a shorter command."
)

# Exit status that makes Grok hold a deny even when it cannot read the reply.
DENY_EXIT = 2

MANAGED_CONFIG = Path("/etc/grok/managed_config.toml")
HOOK_MODULE = "tth_grok.command_guard"
# The interpreter arguments and the matcher the image registers the hook with.
# -I keeps the interpreter off the working directory, where the model can write
# modules it would import. Grok's shell tool is ``run_terminal_command``, and
# ``Bash`` is Claude's name for it, which Grok aliases; naming both keeps the
# hook on the shell even if the alias goes.
HOOK_ARGS = ("-I", "-m", HOOK_MODULE)
SHELL_MATCHER = "Bash|run_terminal_command"

# Mounted read-only into every policy sandbox, and into no other.
POLICY_SANDBOX_MARKER = Path("/etc/tth/ca.pem")


def denial(event: Any, allowed: Callable[[str, str], bool] | None = None) -> str | None:
    """Why the shell call in a Grok ``PreToolUse`` event may not go on; None if it may."""
    allowed = allowed or command_allowed
    if not isinstance(event, dict):
        return DENIED
    tool_input = event.get("toolInput")
    if not isinstance(tool_input, dict):
        return DENIED
    if event.get("toolInputTruncated") is not False:
        return TOO_LONG if event.get("toolInputTruncated") is True else DENIED
    command = tool_input.get("command")
    if not isinstance(command, str):
        return DENIED
    cwd = tool_input.get("cwd") or event.get("cwd") or "/"
    return None if isinstance(cwd, str) and allowed(command, cwd) else DENIED


def main() -> None:
    try:
        if command_check_url() is None and not POLICY_SANDBOX_MARKER.exists():
            reason = None
        else:
            reason = denial(json.loads(sys.stdin.read()))
    except Exception:
        reason = DENIED
    if reason is None:
        print(json.dumps({"decision": "defer"}))
        return
    output = {"hookEventName": "PreToolUse", "permissionDecision": "deny"}
    print(json.dumps({"hookSpecificOutput": {**output, "permissionDecisionReason": reason}}))
    # Grok takes the JSON reason at exit 2; stderr carries it for a reader that does not.
    print(reason, file=sys.stderr)
    sys.exit(DENY_EXIT)


if __name__ == "__main__":
    main()
