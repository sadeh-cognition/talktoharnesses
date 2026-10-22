"""Session approval grants the adapter holds itself, never the provider.

An ACP ``allow_always`` option reaches the provider's own settings: Cursor
saves a command-prefix allowlist entry in ``~/.cursor/cli-config.json``,
shared by every conversation in the sandbox, and Grok's covers every bash
command. So ``allow_session`` answers the native request once, and the
adapter allows the same call again for the rest of its native session.
"""

from __future__ import annotations

import json
from typing import Any, cast
from uuid import UUID

from tth_types.enums import ApprovalDecision


def grant_key(params: dict[str, Any], reported: dict[str, Any] | None = None) -> str | None:
    """The approved call's identity: its tool call's kind, title and input.

    Narrower than a provider's prefix rule on purpose, like Claude Code's and
    Codex's session grants: allowing a command for the session allows that
    command. The input is the request's ``rawInput``, else ``reported``, what
    the tool call itself reported (Cursor's permission requests carry none).
    The model's free-text ``description`` is not part of what was approved. A
    request without a tool call or a known input grants nothing: its title
    alone would cover the same tool with any arguments.
    """
    tool_call = params.get("toolCall")
    if not isinstance(tool_call, dict):
        return None
    call = cast(dict[str, Any], tool_call)
    raw = call.get("rawInput")
    if raw is None or raw == {}:
        raw = reported
    if isinstance(raw, dict):
        raw = {
            key: value for key, value in cast(dict[str, Any], raw).items() if key != "description"
        }
    if not raw:
        return None
    return json.dumps([call.get("kind"), call.get("title"), raw], sort_keys=True, default=str)


class SessionGrants:
    """The calls allowed for one native session; a new adapter starts with none."""

    def __init__(self) -> None:
        self._granted: set[str] = set()
        self._asked: dict[UUID, str] = {}

    def covers(self, params: dict[str, Any], reported: dict[str, Any] | None = None) -> bool:
        key = grant_key(params, reported)
        return key is not None and key in self._granted

    def asked(
        self,
        interaction_id: UUID,
        params: dict[str, Any],
        reported: dict[str, Any] | None = None,
    ) -> None:
        key = grant_key(params, reported)
        if key is not None:
            self._asked[interaction_id] = key

    def answered(self, interaction_id: UUID, decision: ApprovalDecision | None) -> None:
        """Record the answer; ``None`` drops a request that was never answered."""
        key = self._asked.pop(interaction_id, None)
        if key is not None and decision is ApprovalDecision.ALLOW_SESSION:
            self._granted.add(key)
