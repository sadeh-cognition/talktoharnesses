---
type: architecture
title: Provider Adapters
status: implemented
audiences:
  - developer
tags:
  - type/architecture
  - audience/developer
last_verified: 2026-12-08
verified_against_commit: 7a015bca401e5699f891f547518ef61a2da99311
---

# Provider Adapters

Each kind lives in its own split project (`tth-<kind>`) under `tth_<kind>.harness` with adapter, probe, compatibility, and control modules; Grok and Cursor carry their own copies of the ACP machinery. The proxy keeps the `HarnessAdapter` protocol re-export, registry, generic `RemoteHarnessAdapter`, and split lifecycle configuration.

The uncommitted ACP correlation fix discards and logs replies without a live
request, including duplicate replies and replies arriving after local cancellation.
Such replies cannot resolve another request or abort the connection's pending
turns. Request IDs retain exact string/integer matching; matching remote errors
still fail their own request, and malformed frames still fail the connection.
This prevents an uncorrelated Grok reply from ending an active workflow turn;
the reason Grok emitted the original reply remains unverified.
Implementation evidence: `tth-grok/src/tth_grok/acp/connection.py` and its
synchronized Cursor copy. Test evidence: both splits' `tests/acp/test_connection.py`
and `tth-grok/tests/harness/test_adapter.py`, including successful terminal and
usage events after an injected unmatched response.

Adapters normalize native streams into `HarnessEvent` and
`HarnessInteractionRequest`. Provider token accounting is normalized into
turn-scoped `usage_updated` events without inventing omitted categories. The
Cursor adapter accepts ACP usage shapes, but verified Cursor Agent releases do
not emit them. Capability flags are adapter-owned and copied onto probed
identities. The proxy registry constructs a remote adapter per kind; each split
constructs its own adapter per session.

Every split adapter implements `ModelCallReader`, reading back from its
harness's own on-disk session records what it sent its model on each call of an
ended turn (reporting any section kinds the harness omits in `unrecorded`). See
[Model call capture](../interfaces/model-call-capture.md).

Live gates prove create, resume, meaningful token usage, and advertised
capabilities against the packaged floor through the official HTTP client, with
the kind's split running in its on-demand Docker sandbox. The
Cursor gate currently exposes the upstream ACP token-usage gap rather than
passing it.

Muse Code uses the official MSP v1 command plane over `muse serve`. Its
self-contained split is `tth-muse`; shared wire models remain in `tth-types`.
Its Python connection follows Meta's SDK command identities, acknowledgment
checks, and non-admission retries. Approval delivery shares the first decision's
outcome across concurrent calls and replay.
Implementation evidence: `tth-muse/src/tth_muse/harness/`. Protocol fixtures and
adapter tests: `tth-muse/tests/test_muse.py`.

Antigravity runs `agy acp --disable-telemetry` (plus
`--dangerously-skip-permissions` in yolo) as a supervised process, like Cursor's
ACP split, with its own allowlist (`antigravity_acp_protocol`): agy's tool-call
updates carry its tool `name` and `args` beside the ACP fields, permission
requests repeat the whole tool call, and `elicitation/create` is the one extra
inbound request. A `run_command` approval carries the command line as its
command action; `view_file`, `edit_file` and `delete_file` approvals carry a
file action, `read_url_content` and `search_web` a network action. A session
request answered `-32000` authenticates once with `gemini-api-key` when
`GEMINI_API_KEY` is set (a seeded Google login signs in silently before that).
Allow-for-session grants ignore agy's per-call `toolSummary` and
`WaitMsBeforeAsync`, so the same command is covered when asked again.
Since 2026-12-08 Antigravity resumes sessions with ACP `session/resume`
(requiring `agentCapabilities.sessionCapabilities.resume`, advertised since
1.4.12) rather than `session/load`: on large sessions `agy 1.5.14` streams
`session/load` history replay notifications asynchronously past its JSON-RPC
response and even past subsequent configuration responses, which raced the
normalizer into `session/update without an active turn` and closed the ACP
connection. `session/resume` reattaches without history replay while returning
the same `configOptions` payload. Across all three ACP splits (`tth-antigravity`,
`tth-cursor`, `tth-grok`), `_describe_fault_details` logs explicit
protocol-enum tag paths (`kind`, `params.toolCall.kind`, `params.update.kind`,
`params.update.sessionUpdate`, and `params.toolCall.rawInput.variant`) without
logging user content or arbitrary tool arguments.
Implementation evidence: `tth-antigravity/src/tth_antigravity/` and the three
ACP splits' `acp/connection.py`. Tests: `tth-antigravity/tests/` (fake `agy acp`
process and recorded 1.4.12 and 1.5.14 frames) and each ACP split's
`tests/acp/test_connection.py`.

Codex's MCP tool confirmation elicitations are parsed in its adapter-owned
schemas and normalized into existing approval interactions. Responses use the
MCP `action` and `content` fields instead of command/file approval `decision`.
Implementation: `tth-codex/src/tth_codex/harness/`. Regression evidence:
`tth-codex/tests/harness/test_mcp_approvals.py`. Supported request shapes and
remaining gaps are recorded in
[Resolve approvals and structured questions](../requirements/resolve-approvals-and-structured-questions.md).

Codex SDK `error` notifications retain their native message as provider warnings.
`willRetry` selects `provider_retry` or `provider_error`; neither notification
ends the active turn. The native `turn/completed` notification determines the
outcome, including the provider's terminal error message. This prevents a model
capacity error from being replaced by an unsupported-notification failure and
allows native retries to finish. Implementation evidence:
`tth-codex/src/tth_codex/harness/{adapter,schemas,normalizer}.py`.
Test evidence: `tth-codex/tests/harness/test_error_notifications.py` exercises
the pinned SDK's slotted notifications, recovery, terminal errors, and duplicate
completion delivery.

The proxy dispatcher also appends these existing `provider_warning` payloads
without settling the turn. Previously its streaming-event allowlist omitted
them, so a native retry warning became an unsupported-event failure despite
the adapter's handling above. Evidence:
`src/talktoharnesses/application/event_dispatcher.py` and
`tests/unit/application/test_event_dispatcher.py` (retry and error warnings).

Codex workspace-write sessions in Git repositories now select a permissions
profile extending `:workspace`, with explicit writes to the resolved Git and
common directories. Ordinary and linked-worktree commits can run without
granting writes to parent directories or disabling the inner sandbox. Start and
resume use the same profile selection. Other modes, approval selection, and
Project mounts are unchanged; network is unchanged outside a sandbox policy
(see the 2026-11-15 network paragraph below). This implements the
[approved worktree integration fix](../../raw/product/codex-worktree-commits.md).
Under a sandbox policy the profile adds exactly the session's
`WorkspaceGrant` (2026-11-06), which the proxy derives from the scope's mount
plan: the session's workspace roots that the scope mounts writable, such as
linked worktrees of a policy's companion repositories, and the Git
directories of their checkouts that it mounts writable too (each worktree's
own one must be named, or Codex keeps it read-only behind the worktree's
`.git` file). The split asks Git nothing under a grant: a session can rewrite
a worktree's `commondir`, and a code review on 2026-11-06 reproduced how the
earlier discovery then granted the next session writes to another
repository's Git directory. A companion's hooks, configuration and other
worktrees are not in the grant's terms at all: the scope binds them read-only
inside the companion's writable Git directory, and Codex's sandbox keeps those
binds read-only within a directory it grants. A Codex split image built
before grants is refused under a policy rather than started without one.
Without a policy there is no grant; the profile adds only the working
directory's own Git directories, as before, and workspace roots stay
read-only. The Git lookup runs off the event loop, and one that fails fails
the session start. See
[Project sandbox policies](../requirements/project-sandbox-policies.md) for how
the grant is derived.
With or without a policy, the profile also makes the toolchain caches writable
(2026-11-08): the directories `UV_CACHE_DIR`, `UV_PYTHON_INSTALL_DIR`,
`npm_config_cache`, `COREPACK_HOME`, `npm_config_store_dir` and
`YARN_CACHE_FOLDER` name in the split's environment, which the sandbox
manager sets from `TOOLCHAIN_ENV` on the `/data` volume and a passthrough
cannot override. The split creates each one before granting it, because Codex
cannot create a granted directory under a read-only parent. The rest of
`/data`, including TTH's workspace setup state, stays read-only. Before, a
workspace-write session's `uv run` or `npm install` failed with a read-only
file system on `/data` (Agentbahn run 84), or asked for an escalation when the
session was not yolo.
Implementation evidence: `tth-codex/src/tth_codex/harness/permissions.py` and
`adapter.py`. Test evidence: `tth-codex/tests/harness/test_permissions.py` uses
real Git and the pinned Codex sandbox for ordinary and linked repositories,
including denied protected-path, unrelated-directory, and network attempts;
`test_a_granted_companion_worktree_commits_inside_the_scopes_binds` reproduces
the scope's binds of a companion's Git directory in an unprivileged mount
namespace and, in it, commits in a companion worktree under `$HOME` (outside
`:workspace`'s writable `/tmp`) while refused the companion's hooks,
configuration, `HEAD` and another worktree's `commondir`; it fails without the
`worktrees` bind;
`test_a_grant_is_applied_as_given` shows nothing discovered is added;
`test_toolchain_caches_are_created_and_granted` and
`test_a_toolchain_cache_is_writable_in_the_codex_sandbox` show the caches
created, granted with and without a grant, writable in the pinned Codex
sandbox, and the volume's other directories refused;
`tests/unit/remote/test_sandbox_and_registry.py::test_codex_grants_every_toolchain_directory`
keeps the split's variable list in step with `TOOLCHAIN_ENV`; and
`tth-codex/tests/harness/test_adapter.py::test_start_and_every_resume_attempt_carry_the_workspace_grant`
covers start and both resume attempts.
Under a sandbox policy the profile also turns network access on
(`network.enabled`, 2026-11-15), per the
[Codex network under a sandbox policy amendment](../../raw/product/codex-policy-network-amendment.md):
the scope's gateway admits only the policy's allowlisted requests, so
Codex's own denial only blocked what the policy allows. Before, Agentbahn run
189's yolo step could not download a PyPI package the policy admits, and its
HTTP client tests got `EPERM` creating their loopback server's socket. The
grant carries the decision explicitly: `WorkspaceGrant.network` is set only
by the policy scope (`IsolatedSandbox.workspace_grant`), whose gateway decides
what leaves the sandbox, and the split turns network on only when it is set,
so a grant that names no path but turns network on still selects the profile.
Without a policy no grant is sent, the sandbox has open network, and the
profile keeps Codex's denial, as the
[Codex yolo full access withdrawal](../../raw/product/codex-yolo-full-access-withdrawal.md)
requires. A split image built before the field refuses it as it refuses a
grant: Codex is refused with a rebuild hint, and Claude Code starts without
the grant. The filesystem limits, approval policy and sandbox level are
unchanged. Implementation evidence:
`tth-types/src/tth_types/harness.py` (`WorkspaceGrant.network`),
`src/talktoharnesses/remote/isolated_sandbox.py` (`workspace_grant`),
`src/talktoharnesses/remote/adapter.py` (`_refused_unknown_field`) and
`tth-codex/src/tth_codex/harness/permissions.py` (`git_workspace_config`).
Test evidence: `tth-codex/tests/harness/test_permissions.py`:
`test_a_grant_is_applied_as_given` and
`test_network_stays_denied_unless_the_grant_turns_it_on` cover the profile
with and without network,
`test_a_policy_session_binds_and_reaches_a_loopback_server` binds and
reaches a loopback server in the pinned Codex sandbox under a policy and sees
the socket refused without one, and `test_git_metadata_and_protected_paths`
still sees direct network refused without a grant;
`test_start_and_resume_select_git_profile` shows start and resume send it.
`tests/unit/remote/test_scoped_sandboxes.py::test_a_workspace_of_side_by_side_worktrees_is_writable`
shows the scope's grant turns network on,
`tests/unit/remote/test_remote_adapter.py::test_a_session_without_a_policy_is_sent_no_grant`
shows no grant without a scope, and
`test_a_claude_image_that_predates_grants_starts_without_one` and
`test_a_codex_image_that_predates_grants_is_refused` cover images built
before grants and before their network.

Claude Code gets the writable roots of its session's `WorkspaceGrant`, without
the working directory, as additional working directories
(`ClaudeAgentOptions.add_dirs`, 2026-11-06), so under `acceptEdits` it
accepts edits in a client's linked worktrees of companion repositories as it
does in the working directory, instead of asking for each one. A read-only
dependency root is not one, and without a policy there is no grant and no
additional directory, so edits outside the working directory are asked for as
before. A Claude Code split image built before grants starts without one.
OpenCode, Grok, Cursor, Muse and Prime Agent are sent no grant; they still
only check that the roots exist, and their sessions reach them through
absolute paths and the usual approvals. Implementation evidence:
`tth-claude/src/tth_claude/harness/adapter.py`. Test evidence:
`tth-claude/tests/harness/test_adapter.py::test_start_passes_the_granted_roots_as_additional_directories`.

Codex processes started together on a fresh `CODEX_HOME` race to create its
SQLite state, and the losers exit. The Codex split owns one `CodexHomeGate`
shared by every adapter: probes, session starts, and resumes each start their
Codex process through it, one at a time until one succeeds, then concurrently.
Implementation evidence: `tth-codex/src/tth_codex/harness/codex_home.py`,
`adapter.py`, and `service.py`. Test evidence:
`tth-codex/tests/harness/test_codex_home.py`.

## Related

- [Unified harness adapters](../capabilities/unified-harness-adapters.md)
- [Adapter protocol](../interfaces/adapter-protocol.md)
- [Floor-and-probe compatibility](../capabilities/floor-and-probe-compatibility.md)
- [Compatibility and adapters](../maps/compatibility-and-adapters.md)
- [Report harness token usage](../requirements/report-harness-token-usage.md)
