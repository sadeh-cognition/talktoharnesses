---
type: architecture
title: Provider Adapters
status: implemented
audiences:
  - developer
tags:
  - type/architecture
  - audience/developer
last_verified: 2026-11-01
verified_against_commit: bcdb67dcd446d9a4a1ad91efcbe1497d36973381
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
Implementation evidence: `tth-antigravity/src/tth_antigravity/`. Tests:
`tth-antigravity/tests/` (fake `agy acp` process and recorded 1.4.12 frames).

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
resume use the same profile selection. Other modes, approval selection, Project
mounts, and network restrictions are unchanged. This implements the
[approved worktree integration fix](../../raw/product/codex-worktree-commits.md).
Implementation evidence: `tth-codex/src/tth_codex/harness/permissions.py` and
`adapter.py`. Test evidence: `tth-codex/tests/harness/test_permissions.py` uses
real Git and the pinned Codex sandbox for ordinary and linked repositories,
including denied protected-path, unrelated-directory, and network attempts.
The recorded commit is the baseline for these uncommitted changes.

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
