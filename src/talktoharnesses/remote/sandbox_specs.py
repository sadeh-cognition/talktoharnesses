"""Exhaustive per-HarnessKind sandbox descriptor registry.

Every per-kind sandbox setting (port, env passthrough, credential optionality,
auth file path, RTK seeding, workspace grant mode, container security options,
command-guard hook label requirement, and gateway feature gates) lives in one
table asserted exhaustive over ``HarnessKind`` at import time.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from talktoharnesses.domain.enums import HarnessKind

__all__ = [
    "AuthFileSpec",
    "CLAUDE_LOGIN_ENTRY_FEATURE",
    "HARNESS_SANDBOX_SPECS",
    "HarnessSandboxSpec",
    "RtkInitSpec",
    "WorkspaceGrantMode",
]

# Claude Code 2.1.322 keeps the host's MCP server logins next to its own in
# ~/.claude/.credentials.json. A gateway built before the vault left them out
# refuses the whole file on every request, so every Claude Code sandbox that
# runs on a login file requires this gateway feature.
CLAUDE_LOGIN_ENTRY_FEATURE = "claude-login-entry"


class WorkspaceGrantMode(Enum):
    """What workspace grant a split service accepts on session creation."""

    NONE = "none"
    WRITABLE_ONLY = "writable_only"
    WRITABLE_AND_GIT = "writable_and_git"

    @property
    def sends_grant(self) -> bool:
        return self is not WorkspaceGrantMode.NONE

    @property
    def includes_git(self) -> bool:
        return self is WorkspaceGrantMode.WRITABLE_AND_GIT


@dataclass(frozen=True, slots=True)
class AuthFileSpec:
    """Where a kind's credential file lives on the host and in the container."""

    environment_variable: str
    default_relative_path: Path
    target_directory: str
    target_filename: str = "auth.json"


@dataclass(frozen=True, slots=True)
class RtkInitSpec:
    """How ``rtk init --global`` seeds one kind's home."""

    init_args: tuple[str, ...]
    # Created before ``rtk init``: rtk 0.49 writes its files atomically via a
    # temp file in the target directory and does not create missing parents.
    home_directories: tuple[str, ...]
    # For a kind without an RTK hook: the rules file (relative to the home)
    # that RTK's Codex rules are inlined into after ``rtk init``.
    rules_file: str | None = None


@dataclass(frozen=True, slots=True)
class HarnessSandboxSpec:
    """Complete sandbox configuration descriptor for one ``HarnessKind``."""

    default_port: int
    default_env_passthrough: tuple[str, ...]
    auth_file: AuthFileSpec | None = None
    credential_optional: bool = False
    rtk_init: RtkInitSpec | None = None
    workspace_grant: WorkspaceGrantMode = WorkspaceGrantMode.NONE
    extra_security_opts: tuple[str, ...] = ()
    requires_command_guard_hook: bool = False
    gateway_feature: str | None = None
    login_gateway_feature: str | None = None

    @property
    def uses_native_credentials(self) -> bool:
        """Whether this kind injects a native login file or API key into its sandbox."""
        return self.auth_file is not None or bool(self.default_env_passthrough)


# ``--codex`` rejects ``--auto-patch`` (nothing to patch: rules file only).
_CODEX_RULES = RtkInitSpec(("--codex",), (".codex",), rules_file=".codex/AGENTS.md")

HARNESS_SANDBOX_SPECS: Mapping[HarnessKind, HarnessSandboxSpec] = {
    HarnessKind.GROK: HarnessSandboxSpec(
        default_port=8111,
        default_env_passthrough=("XAI_API_KEY",),
        auth_file=AuthFileSpec(
            "TTH_SANDBOX_GROK_AUTH_FILE",
            Path(".grok/auth.json"),
            "/home/agent/.grok",
        ),
        # Grok appends ~/.grok/AGENTS.md to its system prompt; the Codex files
        # rtk init leaves under ~/.grok's sibling ~/.codex are unread there.
        rtk_init=RtkInitSpec(("--codex",), (".codex", ".grok"), rules_file=".grok/AGENTS.md"),
        requires_command_guard_hook=True,
    ),
    HarnessKind.CURSOR: HarnessSandboxSpec(
        default_port=8112,
        default_env_passthrough=("CURSOR_API_KEY",),
        auth_file=AuthFileSpec(
            "TTH_SANDBOX_CURSOR_AUTH_FILE",
            Path(".config/cursor/auth.json"),
            "/home/agent/.config/cursor",
        ),
        # Cursor init also writes the Claude Code files under ~/.claude.
        rtk_init=RtkInitSpec(("--agent", "cursor", "--auto-patch"), (".claude", ".cursor")),
    ),
    HarnessKind.CODEX: HarnessSandboxSpec(
        default_port=8113,
        default_env_passthrough=("OPENAI_API_KEY",),
        auth_file=AuthFileSpec(
            "TTH_SANDBOX_CODEX_AUTH_FILE",
            Path(".codex/auth.json"),
            "/home/agent/.codex",
        ),
        rtk_init=_CODEX_RULES,
        workspace_grant=WorkspaceGrantMode.WRITABLE_AND_GIT,
        # Codex runs its own nested sandbox (Landlock + seccomp), blocked by
        # Docker's default seccomp profile.
        extra_security_opts=("seccomp=unconfined",),
    ),
    HarnessKind.CLAUDE: HarnessSandboxSpec(
        default_port=8114,
        default_env_passthrough=("ANTHROPIC_API_KEY",),
        auth_file=AuthFileSpec(
            "TTH_SANDBOX_CLAUDE_AUTH_FILE",
            Path(".claude/.credentials.json"),
            "/home/agent/.claude",
            target_filename=".credentials.json",
        ),
        workspace_grant=WorkspaceGrantMode.WRITABLE_ONLY,
        login_gateway_feature=CLAUDE_LOGIN_ENTRY_FEATURE,
    ),
    HarnessKind.OPENCODE: HarnessSandboxSpec(
        default_port=8115,
        default_env_passthrough=("OPENCODE_API_KEY",),
        auth_file=AuthFileSpec(
            "TTH_SANDBOX_OPENCODE_AUTH_FILE",
            Path(".local/share/opencode/auth.json"),
            "/home/agent/.local/share/opencode",
        ),
        credential_optional=True,
        rtk_init=RtkInitSpec(("--opencode", "--auto-patch"), (".config/opencode/plugins",)),
    ),
    HarnessKind.PRIME_AGENT: HarnessSandboxSpec(
        default_port=8116,
        default_env_passthrough=(),
        # Prime Agent 0.10 reads its prime-inference key from its own login,
        # never the Prime CLI's ~/.prime/config.json.
        auth_file=AuthFileSpec(
            "TTH_SANDBOX_PRIME_AGENT_AUTH_FILE",
            Path(".prime/agent/auth.json"),
            "/home/agent/.prime/agent",
        ),
    ),
    HarnessKind.MUSE: HarnessSandboxSpec(
        default_port=8117,
        default_env_passthrough=("META_API_KEY",),
        auth_file=AuthFileSpec(
            "TTH_SANDBOX_MUSE_AUTH_FILE",
            Path(".config/muse/auth.json"),
            "/home/agent/.config/muse",
        ),
        # Muse reads its own ~/.config/muse/AGENTS.md as personal rules.
        rtk_init=RtkInitSpec(
            ("--codex",), (".codex", ".config/muse"), rules_file=".config/muse/AGENTS.md"
        ),
    ),
    HarnessKind.ANTIGRAVITY: HarnessSandboxSpec(
        default_port=8118,
        # agy authenticates with it only when no Google login was seeded.
        default_env_passthrough=("GEMINI_API_KEY",),
        # agy's Google login (`agy` then "Log in with Google").
        auth_file=AuthFileSpec(
            "TTH_SANDBOX_ANTIGRAVITY_AUTH_FILE",
            Path(".gemini/antigravity-cli/antigravity-oauth-token"),
            "/home/agent/.gemini/antigravity-cli",
            target_filename="antigravity-oauth-token",
        ),
        # agy reads ~/.gemini/GEMINI.md as its global rules.
        rtk_init=RtkInitSpec(("--codex",), (".codex", ".gemini"), rules_file=".gemini/GEMINI.md"),
        gateway_feature=f"kind-{HarnessKind.ANTIGRAVITY.value}",
    ),
    HarnessKind.HARNESS: HarnessSandboxSpec(
        default_port=8119,
        default_env_passthrough=(),
        # tth-harness reaches local and cloud providers exclusively through the
        # host provider relay; no native credential file enters the sandbox or
        # the gateway's CredentialVault.
        auth_file=None,
        workspace_grant=WorkspaceGrantMode.WRITABLE_ONLY,
        gateway_feature="provider-relay",
    ),
}
assert set(HARNESS_SANDBOX_SPECS) == set(HarnessKind), (
    f"HARNESS_SANDBOX_SPECS missing kinds: {set(HarnessKind) - set(HARNESS_SANDBOX_SPECS)}"
)
