"""Grok ACP native → canonical HarnessEvent normalization."""

from __future__ import annotations

from typing import Any

from tth_types.enums import FileOperation
from tth_types.harness import ApprovalAction, FileApprovalAction, NetworkApprovalAction

from tth_grok.acp.base_normalizer import BaseAcpSessionNormalizer, _as_dict, _optional_int
from tth_grok.acp.schemas.grok_ext import (
    grok_file_permission_target,
    grok_is_network_permission,
    grok_mcp_permission_tool_name,
    grok_mcp_tool_call_name,
)


class AcpSessionNormalizer(BaseAcpSessionNormalizer):
    """Grok ACP normalizer: Grok MCP tool naming and typed permission actions."""

    def _tool_call_name(self, update: dict[str, Any]) -> str:
        # An MCP call is named after its target, not Grok's ``use_tool``
        # wrapper, so callers can tell the servers' tools apart.
        return grok_mcp_tool_call_name(update) or super()._tool_call_name(update)

    def _permission_tool_name(self, tool_call: dict[str, Any]) -> str:
        # An MCP call is reported under its fully qualified name rather
        # than Grok's title so approval policy can key on the server.
        raw_input = _as_dict(tool_call.get("rawInput"))
        if raw_input is not None:
            mcp_tool_name = grok_mcp_permission_tool_name(raw_input)
            if mcp_tool_name is not None:
                return mcp_tool_name
        return super()._permission_tool_name(tool_call)

    def _normalize_harness_approval_action(
        self,
        tool_call: dict[str, Any],
        input_map: dict[str, Any] | None,
    ) -> ApprovalAction | None:
        if input_map is None:
            return None
        if grok_is_network_permission(input_map):
            return NetworkApprovalAction()
        grok_target = grok_file_permission_target(input_map)
        if grok_target is not None:
            grok_path, grok_op = grok_target
            return FileApprovalAction(path=grok_path, operation=FileOperation(grok_op))
        return None


__all__ = ["AcpSessionNormalizer", "_optional_int"]
