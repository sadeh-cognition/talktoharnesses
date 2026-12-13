"""Cursor ACP native → canonical HarnessEvent normalization."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from tth_cursor.acp.base_normalizer import BaseAcpSessionNormalizer, _optional_int


class AcpSessionNormalizer(BaseAcpSessionNormalizer):
    """Cursor ACP normalizer: refine MCP tool call names from permission requests."""

    def _on_permission_tool_call(self, interaction_id: UUID, tool_call: dict[str, Any]) -> None:
        super()._on_permission_tool_call(interaction_id, tool_call)
        tool_call_id = tool_call.get("toolCallId")
        if isinstance(tool_call_id, str):
            title = tool_call.get("title")
            state = self._tools.get(tool_call_id)
            if isinstance(title, str) and title and state is not None:
                # Cursor's tool_call names an MCP call only "MCP: tool";
                # its permission request names the server and tool.
                state.name = title


__all__ = ["AcpSessionNormalizer", "_optional_int"]
