# Supported Harnesses

This document is generated from compatibility data owned by the split projects.
Do not edit provider tables by hand; regenerate via
`uv run python scripts/render_supported.py`.

Each harness publishes a **floor** (minimum identity and platforms) and
adapter-owned capability flags. Models and efforts are discovered at probe
from the installed CLI; each kind states which modes it applies, and a
mode a kind does not apply is rejected. Newer identities above the floor
are accepted; `latest_verified` is advisory only.

## Grok

- Adapter version: `2026.8.5`
- Floor: CLI `>= 1.0.0` on linux
- Latest verified: `1.0.70 (f50904eaee6c)` on linux
- Models and efforts are discovered at probe from the installed CLI.
- Modes: none; any mode other than `default` is rejected.
- ACP: v1

### Adapter capabilities

| Resume | Interrupt | Steer | Multi-interaction | Nested | MCP servers |
| --- | --- | --- | --- | --- | --- |
| yes | yes | no | yes | no | yes |

### Notes

- Live create/resume/interaction proven on linux. Interrupt and multi-interaction are published for the same linux gate.

## Cursor

- Adapter version: `2026.8.5`
- Floor: CLI `>= 2026.08.04` on linux
- Latest verified: `2026.08.11-e8db854` on linux
- Models and efforts are discovered at probe from the installed CLI.
- Modes: the values of the session's ACP `mode` config option, read at probe.
- ACP: v1

### Adapter capabilities

| Resume | Interrupt | Steer | Multi-interaction | Nested | MCP servers |
| --- | --- | --- | --- | --- | --- |
| yes | yes | no | yes | no | yes |

### Notes

- Live create/resume, permissions, model-family selection, parameter selection, and Agent/Plan/Ask selection proven on linux. Interrupt and multi-interaction are published for the same linux gate. Tested Cursor Agent releases 2026.08.04, 2026.08.11, and 2026.08.25 omit token usage from ACP, so the live gate is a strict expected failure on its token-usage check and runs every other step. Cursor Agent does not run RTK's hooks.json hook in ACP mode.

## Codex

- Adapter version: `2026.8.5`
- Floor: SDK `0.159.2` + `openai-codex-cli-bin` `0.159.2` (exact) on linux
- Latest verified: `codex-openai-codex-0.159.2` on linux
- Models and efforts are discovered at probe from the installed CLI.
- Modes: `read_only`, `workspace_write` and `full_access`, applied as the sandbox level.

### Adapter capabilities

| Resume | Interrupt | Steer | Multi-interaction | Nested | MCP servers |
| --- | --- | --- | --- | --- | --- |
| yes | yes | yes | no | no | yes |

### Notes

- Broker-compatible approvals use public CodexClient(approval_handler=...) with ApprovalsReviewer.user. Live create/resume/interaction proven on linux. Steer and interrupt are published for the same linux gate. SDK and runtime remain pinned split dependencies.

## Claude Code

- Adapter version: `2026.8.5`
- Floor: SDK `0.1.53` + CLI `>= 2.1.88` on linux
- Latest verified: `claude-agent-sdk-0.1.53-bundled-2.1.88` on linux
- Models and efforts are discovered at probe from the installed CLI.
- Modes: `default`, `acceptEdits` and `plan`, applied as the CLI's permission mode (`bypassPermissions` is `yolo`).

### Adapter capabilities

| Resume | Interrupt | Steer | Multi-interaction | Nested | MCP servers |
| --- | --- | --- | --- | --- | --- |
| yes | yes | yes | yes | no | yes |

### Notes

- Live create/resume/interaction proven on linux with SDK-bundled Claude Code CLI. Interrupt, multi-interaction and steer are published for the same linux gate. A steer reaches the model through the PostToolUse hook after the next tool result, or as the turn's next query when the turn ends first. Nested activity is not published: adapters do not emit activity_started. The SDK remains a pinned split dependency; explicit CLI paths at or above the floor are accepted. Modes default, acceptEdits and plan set the SDK permission mode; bypassPermissions is reserved for yolo. Allow-for-session grants are scoped to the CLI session and never written to settings files.

## OpenCode

- Adapter version: `2026.8.5`
- Floor: CLI `>= 1.2.27` on linux
- Latest verified: `opencode-1.18.19` on linux
- Models and efforts are discovered at probe from the installed CLI.
- Modes: the selectable primary agents `opencode agent list` reports, read at probe.

### Adapter capabilities

| Resume | Interrupt | Steer | Multi-interaction | Nested | MCP servers |
| --- | --- | --- | --- | --- | --- |
| yes | yes | yes | yes | no | yes |

### Notes

- Live create/resume/interaction proven on linux for opencode serve loopback HTTP/SSE. Interrupt, multi-interaction and steer are published for the same linux gate. A steer is a message posted to the busy session, which OpenCode answers in the same busy period. Child sessions fold into the parent turn; nested activity is not published.

## Prime Agent

- Adapter version: `2026.8.5`
- Floor: CLI `>= 0.7.1` on linux
- Latest verified: `prime-agent-0.7.1` on linux
- Models and efforts are discovered at probe from the installed CLI.
- Modes: none; any mode is rejected (effort replaced it).
- Transport: JSONL RPC

### Adapter capabilities

| Resume | Interrupt | Steer | Multi-interaction | Nested | MCP servers |
| --- | --- | --- | --- | --- | --- |
| yes | yes | yes | no | no | no |

### Notes

- Uses Prime Agent's official JSONL RPC mode. Create, resume, steer, and interrupt are published for the linux live gate.

## Muse Code

- Adapter version: `2026.8.5`
- Floor: CLI `>= 1.0.3-R2198.1` on linux
- Latest verified: _none_
- Models and efforts are discovered at probe from the installed CLI.
- Modes: none; any mode other than `default` is rejected (MSP takes only the approval policy).

### Adapter capabilities

| Resume | Interrupt | Steer | Multi-interaction | Nested | MCP servers |
| --- | --- | --- | --- | --- | --- |
| yes | yes | yes | yes | no | yes |

### Notes

- Uses the official Muse Session Protocol v1 over muse serve. Models come from model/list; mode and effort discovery are not exposed by MSP. Approval-ledger durability errors after resume reproduce with the official SDK on Muse 1.0.3-R2198.1; the live delivery gate fails and latest_verified remains unset.
