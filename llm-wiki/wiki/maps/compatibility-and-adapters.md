---
type: map
title: Compatibility and Adapters
status: maintained
audiences:
  - developer
tags:
  - type/map
  - audience/developer
last_verified: 2026-12-08
verified_against_commit: 7a015bca401e5699f891f547518ef61a2da99311
---

# Compatibility and Adapters

Compatibility is a packaged floor plus live probe. Adapters must not claim operations they do not implement.

## Providers

Grok, Cursor, Codex, Claude Code, OpenCode, Prime Agent, Muse Code, and Antigravity each have a
split-owned adapter, packaged floor JSON, and live gate. Every live gate reaches
the split through its on-demand Docker sandbox and requires meaningful
token usage on every successful turn it checks. The Cursor gate is a strict
expected failure on that requirement, because verified Cursor Agent releases
omit usage from ACP, and runs every other step. Models and efforts come from
the CLI or SDK installed in that split; each kind advertises the modes it
applies.

Muse Code owns its MSP v1 floor in `tth-muse/src/tth_muse/data/compatibility/muse.json`.
Its adapter uses the same HTTP/SSE contract as the existing splits.

Antigravity owns its ACP v1 floor (`agy` 1.4.12, the first release whose
`agy acp` server was verified) in
`tth-antigravity/src/tth_antigravity/data/compatibility/antigravity.json`;
`latest_verified` is `agy-1.5.14`, which passed its live gate end to end on 2026-11-21
(1.4.12 passed on 2026-11-01) and again on 2026-12-08 after switching resume from
`session/load` to `session/resume`.

Grok owns its ACP v1 floor (`>= 1.0.0`) in
`tth-grok/src/tth_grok/data/compatibility/grok.json`; since 2026-12-02 its split
image pins the CLI binary by version and SHA-256, and `latest_verified` is
`1.0.98 (11c359439e88)`, which passed both default and yolo live gates end to end.

Codex brokers MCP tool confirmation elicitations through its existing approval
interactions. See [supported shapes and limitations](../requirements/resolve-approvals-and-structured-questions.md).
Its [adapter](../architecture/provider-adapters.md) preserves native error
messages and retries, with terminal outcomes driven by `turn/completed`.
The proxy retains retry warnings as non-terminal events.
Git workspace permissions also support commits in linked worktrees while
retaining the workspace sandbox's other protections.

## Capability flags

Resume, interrupt, steer, multi-interaction, and nested activity are adapter-owned flags. Resume is claimed only when the live agent advertises session loading (or, on Antigravity, `sessionCapabilities.resume`). `latest_verified` is advisory.

Muse Code `1.0.3-R2198.1` passes the live create/resume usage checks, but
approval delivery after resume can fail with MSP `-32603` and an approval
ledger durability-fence error. The error also reproduces with Meta's SDK
outside TTH and Docker after resuming a completed session. The adapter follows
the SDK's approval routing, decision deduplication, command identities, and
bounded non-admission retries. The live gate checks persisted answer-command
outcomes because interaction counts and turn completion can pass despite failed
delivery. `latest_verified` remains unset. Evidence: `tth-muse/README.md`,
`tth-muse/tests/test_muse.py`, and `tests/live/test_muse_sandbox_live.py`.

## Related

- [Unified harness adapters](../capabilities/unified-harness-adapters.md)
- [Floor-and-probe compatibility](../capabilities/floor-and-probe-compatibility.md)
- [Provider adapters](../architecture/provider-adapters.md)
- [Adapter protocol](../interfaces/adapter-protocol.md)
- [Floor-and-probe compatibility decision](../decisions/floor-and-probe-compatibility.md)
- [Probe and configure harnesses](../requirements/probe-and-configure-harnesses.md)
- [Report harness token usage](../requirements/report-harness-token-usage.md)
