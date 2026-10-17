"""Canonical event payload limits."""

from __future__ import annotations

from uuid import uuid4

from tth_types.enums import ToolOutcome
from tth_types.events import ToolCompletedPayload, ToolRequestedPayload
from tth_types.harness import MAX_TOOL_NAME_CHARS


def test_tool_events_limit_their_tool_name() -> None:
    # Cursor titles a shell call with its whole command.
    long_name = "`python3 -c " + "x" * 300 + "`"
    requested = ToolRequestedPayload(turn_id=uuid4(), tool_id=uuid4(), tool_name=long_name)
    assert len(requested.tool_name) == MAX_TOOL_NAME_CHARS
    assert requested.tool_name.endswith("…")
    completed = ToolCompletedPayload(
        turn_id=uuid4(), tool_id=uuid4(), tool_name="ls", outcome=ToolOutcome.SUCCESS
    )
    assert completed.tool_name == "ls"
