"""Lightweight streamable-HTTP MCP client bridge for ``tth-harness``."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import httpx
from tth_types.harness import HarnessMcpServer

from tth_harness.providers.base import ToolDefinition

logger = logging.getLogger(__name__)

MAX_MCP_OUTPUT_CHARS = 32_000
MAX_TOOL_NAME_LEN = 64
_INVALID_TOOL_NAME_CHARS = re.compile(r"[^A-Za-z0-9_-]+")


def _sanitize_tool_name(server_name: str, raw_name: str, used: set[str]) -> str:
    """Build a provider-safe function name matching ``^[A-Za-z0-9_-]{1,64}$``."""
    sanitized_tool = _INVALID_TOOL_NAME_CHARS.sub("_", raw_name).strip("_") or "tool"
    base = f"mcp__{server_name}__{sanitized_tool}"
    if len(base) <= MAX_TOOL_NAME_LEN and base not in used:
        return base
    digest = hashlib.sha256(f"{server_name}\0{raw_name}".encode()).hexdigest()[:8]
    suffix = f"_{digest}"
    candidate = f"{base[: MAX_TOOL_NAME_LEN - len(suffix)]}{suffix}"
    counter = 1
    while candidate in used:
        extra = f"_{digest}_{counter}"
        candidate = f"{base[: MAX_TOOL_NAME_LEN - len(extra)]}{extra}"
        counter += 1
    return candidate


@dataclass(frozen=True, slots=True)
class BoundMcpTool:
    public_name: str
    canonical_name: str
    server_name: str
    tool_name: str
    url: str
    headers: dict[str, str]
    definition: ToolDefinition


class McpBridge:
    """Discovers and invokes tools from configured streamable-HTTP MCP servers."""

    def __init__(self, servers: Sequence[HarnessMcpServer]) -> None:
        self._servers = tuple(servers)
        self._tools: dict[str, BoundMcpTool] = {}
        self._session_ids: dict[str, str] = {}
        self._next_id = 1

    @property
    def definitions(self) -> list[ToolDefinition]:
        return [bound.definition for bound in self._tools.values()]

    def has_tool(self, name: str) -> bool:
        return name in self._tools

    def approval_tool_name(self, name: str) -> str:
        """Canonical ``mcp__<server>__<tool>`` name for approval matching."""
        bound = self._tools.get(name)
        return bound.canonical_name if bound is not None else name

    async def initialize(self, client: httpx.AsyncClient) -> None:
        self._tools.clear()
        if not self._servers:
            return
        per_server = await asyncio.gather(
            *(self._initialize_server(client, server) for server in self._servers)
        )
        used: set[str] = set()
        for raw_tools in per_server:
            for server_name, raw_name, url, headers, description, parameters in raw_tools:
                public_name = _sanitize_tool_name(server_name, raw_name, used)
                used.add(public_name)
                canonical_name = f"mcp__{server_name}__{raw_name}"
                self._tools[public_name] = BoundMcpTool(
                    public_name=public_name,
                    canonical_name=canonical_name,
                    server_name=server_name,
                    tool_name=raw_name,
                    url=url,
                    headers=headers,
                    definition=ToolDefinition(
                        name=public_name,
                        description=description,
                        parameters=parameters,
                    ),
                )

    async def _initialize_server(
        self, client: httpx.AsyncClient, server: HarnessMcpServer
    ) -> list[tuple[str, str, str, dict[str, str], str, dict[str, Any]]]:
        headers = {h.name: h.value for h in server.headers}
        try:
            await self._rpc(
                client,
                server.name,
                server.url,
                headers,
                "initialize",
                {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "tth-harness", "version": "0.1.0"},
                },
            )
            await self._notify(
                client,
                server.name,
                server.url,
                headers,
                "notifications/initialized",
            )
            result = await self._rpc(client, server.name, server.url, headers, "tools/list", {})
        except Exception as exc:
            logger.warning("Failed to initialize MCP server %s: %s", server.name, exc)
            return []
        raw_tools = result.get("tools") if isinstance(result, dict) else None
        if not isinstance(raw_tools, list):
            return []
        discovered: list[tuple[str, str, str, dict[str, str], str, dict[str, Any]]] = []
        for item in raw_tools:
            if not isinstance(item, dict):
                continue
            raw_name = item.get("name")
            if not isinstance(raw_name, str) or not raw_name:
                continue
            description = str(item.get("description") or f"MCP tool {raw_name} on {server.name}")
            schema = item.get("inputSchema")
            parameters: dict[str, Any] = (
                dict(schema) if isinstance(schema, dict) else {"type": "object", "properties": {}}
            )
            discovered.append((server.name, raw_name, server.url, headers, description, parameters))
        return discovered

    async def call_tool(
        self, client: httpx.AsyncClient, name: str, arguments: dict[str, Any]
    ) -> tuple[bool, str]:
        bound = self._tools.get(name)
        if bound is None:
            return False, f"Unknown MCP tool: {name}"
        try:
            result = await self._rpc(
                client,
                bound.server_name,
                bound.url,
                bound.headers,
                "tools/call",
                {"name": bound.tool_name, "arguments": arguments},
            )
        except Exception as exc:
            return False, f"MCP tool error: {exc}"
        is_error = bool(result.get("isError")) if isinstance(result, dict) else False
        content = result.get("content") if isinstance(result, dict) else None
        if isinstance(content, list):
            parts = [
                str(block.get("text"))
                for block in content
                if isinstance(block, dict) and block.get("text") is not None
            ]
            text = "\n".join(parts) if parts else json.dumps(result)
        else:
            text = json.dumps(result)
        if len(text) > MAX_MCP_OUTPUT_CHARS:
            text = text[:MAX_MCP_OUTPUT_CHARS] + "\n... (MCP output truncated)"
        return (not is_error), text

    def _request_headers(self, server_name: str, base_headers: dict[str, str]) -> dict[str, str]:
        headers = {
            **base_headers,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        session_id = self._session_ids.get(server_name)
        if session_id:
            headers["Mcp-Session-Id"] = session_id
        return headers

    async def _notify(
        self,
        client: httpx.AsyncClient,
        server_name: str,
        url: str,
        base_headers: dict[str, str],
        method: str,
        params: dict[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        response = await client.post(
            url,
            headers=self._request_headers(server_name, base_headers),
            json=payload,
            timeout=60.0,
        )
        new_session_id = response.headers.get("mcp-session-id")
        if new_session_id:
            self._session_ids[server_name] = new_session_id
        if response.status_code >= 400:
            raise RuntimeError(f"HTTP {response.status_code}")

    async def _rpc(
        self,
        client: httpx.AsyncClient,
        server_name: str,
        url: str,
        base_headers: dict[str, str],
        method: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        response = await client.post(
            url,
            headers=self._request_headers(server_name, base_headers),
            json={"jsonrpc": "2.0", "id": req_id, "method": method, "params": params},
            timeout=60.0,
        )
        new_session_id = response.headers.get("mcp-session-id")
        if new_session_id:
            self._session_ids[server_name] = new_session_id
        if response.status_code >= 400:
            raise RuntimeError(f"HTTP {response.status_code}")

        content_type = response.headers.get("content-type", "")
        if "text/event-stream" in content_type:
            payload = _parse_sse_jsonrpc(response.text, expected_id=req_id)
        else:
            payload = response.json()
        if not isinstance(payload, dict):
            raise RuntimeError("Invalid JSON-RPC response")
        if "error" in payload and payload["error"] is not None:
            raise RuntimeError(str(payload["error"]))
        result = payload.get("result")
        return result if isinstance(result, dict) else {}


def _parse_sse_jsonrpc(text: str, *, expected_id: int | None = None) -> dict[str, Any]:
    fallback: dict[str, Any] = {}
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        raw = line.removeprefix("data:").strip()
        if not raw:
            continue
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(parsed, dict):
            continue
        if expected_id is not None and parsed.get("id") == expected_id:
            return parsed
        if "result" in parsed or "error" in parsed:
            fallback = parsed
    return fallback
