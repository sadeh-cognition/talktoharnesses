"""MCP name normalization for Antigravity ACP tool calls."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class McpToolNameNormalizer:
    """Rewrite agy's ``mcp_<server>_<tool>`` names to canonical ``mcp__<server>__<tool>``."""

    canonical_prefixes: tuple[str, ...] = ()
    wire_prefixes: tuple[tuple[str, str], ...] = ()

    @classmethod
    def from_servers(cls, server_names: Iterable[str]) -> McpToolNameNormalizer:
        unique = sorted(
            {name for name in server_names if name},
            key=lambda name: (-len(name), name),
        )
        if not unique:
            return cls()
        by_prefix = {f"mcp_{name}_": name for name in unique}
        for name in unique:
            if "-" in name:
                by_prefix.setdefault(f"mcp_{name.replace('-', '_')}_", name)
        return cls(
            canonical_prefixes=tuple(f"mcp__{name}__" for name in unique),
            wire_prefixes=tuple(
                sorted(by_prefix.items(), key=lambda pair: (-len(pair[0]), pair[0]))
            ),
        )

    def normalize(self, name: str) -> str:
        if not self.wire_prefixes or not name.startswith("mcp_"):
            return name
        if name.startswith(self.canonical_prefixes):
            return name
        for prefix, server in self.wire_prefixes:
            if name.startswith(prefix) and (tool := name.removeprefix(prefix)):
                return f"mcp__{server}__{tool}"
        return name
