"""The tth-<kind> split projects, shared by every script that iterates over them."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

ROOT = Path(__file__).resolve().parents[1]

FloorStyle = Literal["cli", "claude_sdk", "codex_sdk"]
TransportStyle = Literal["none", "acp", "jsonl_rpc"]


@dataclass(frozen=True, slots=True)
class SplitSpec:
    kind: str  # directory suffix, e.g. "prime-agent"
    title: str
    executable: str | None  # CLI name resolved from PATH, None for SDK-managed kinds
    floor_style: FloorStyle
    transport_style: TransportStyle
    modes_doc: str

    @property
    def kind_value(self) -> str:
        """HarnessKind value (underscored), e.g. ``prime_agent``."""
        return self.kind.replace("-", "_")

    @property
    def package(self) -> str:
        """Python package inside the split, e.g. ``tth_prime_agent``."""
        return package_name(self.kind)

    @property
    def upper(self) -> str:
        return self.kind_value.upper()

    @property
    def root(self) -> Path:
        return split_root(self.kind)

    @property
    def group(self) -> Literal["sdk", "supervised"]:
        return "sdk" if self.executable is None else "supervised"


SPLIT_SPECS: tuple[SplitSpec, ...] = (
    SplitSpec(
        kind="grok",
        title="Grok",
        executable="grok",
        floor_style="cli",
        transport_style="acp",
        modes_doc="none; any mode other than `default` is rejected.",
    ),
    SplitSpec(
        kind="cursor",
        title="Cursor",
        executable="cursor-agent",
        floor_style="cli",
        transport_style="acp",
        modes_doc="the values of the session's ACP `mode` config option, read at probe.",
    ),
    SplitSpec(
        kind="codex",
        title="Codex",
        executable=None,
        floor_style="codex_sdk",
        transport_style="none",
        modes_doc="`read_only`, `workspace_write` and `full_access`, applied as the sandbox level.",
    ),
    SplitSpec(
        kind="claude",
        title="Claude Code",
        executable=None,
        floor_style="claude_sdk",
        transport_style="none",
        modes_doc="`default`, `acceptEdits` and `plan`, applied as the CLI's permission mode "
        "(`bypassPermissions` is `yolo`).",
    ),
    SplitSpec(
        kind="opencode",
        title="OpenCode",
        executable="opencode",
        floor_style="cli",
        transport_style="none",
        modes_doc="the selectable primary agents `opencode agent list` reports, read at probe.",
    ),
    SplitSpec(
        kind="prime-agent",
        title="Prime Agent",
        executable="prime-agent",
        floor_style="cli",
        transport_style="jsonl_rpc",
        modes_doc="none; any mode other than `default` is rejected (effort replaced it).",
    ),
    SplitSpec(
        kind="muse",
        title="Muse Code",
        executable="muse",
        floor_style="cli",
        transport_style="none",
        modes_doc=(
            "none; any mode other than `default` is rejected (MSP takes only the approval policy)."
        ),
    ),
    SplitSpec(
        kind="antigravity",
        title="Antigravity",
        executable="agy",
        floor_style="cli",
        transport_style="acp",
        modes_doc="the values of the session's ACP `mode` config option, read at probe: "
        "`default`, `accept-edits`, `auto` and `plan` on agy 1.5.14, none on 1.4.12. "
        "`accept-edits` and `auto` let agy approve edits (and, in `auto`, commands it "
        "judges safe, which bypass TTH's approval-only command guard) without asking TTH; "
        "`plan` hands its plan to an execution model that edits, so no mode is read-only.",
    ),
    SplitSpec(
        kind="harness",
        title="tth-harness",
        executable=None,
        floor_style="cli",
        transport_style="none",
        modes_doc="`code` (default, coding-agent tools and MCP) and `model` (tool-less inference).",
    ),
)

SPLIT_BY_KIND: dict[str, SplitSpec] = {spec.kind: spec for spec in SPLIT_SPECS}

# Directory suffixes: the split for kind ``k`` lives at ``ROOT / f"tth-{k}"``.
KINDS: tuple[str, ...] = tuple(spec.kind for spec in SPLIT_SPECS)


def package_name(kind: str) -> str:
    """Python package inside the split, e.g. ``tth_prime_agent``."""
    return "tth_" + kind.replace("-", "_")


def split_root(kind: str) -> Path:
    return ROOT / f"tth-{kind}"
