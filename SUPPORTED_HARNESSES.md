# Supported Harnesses

This document is generated from compatibility data owned by the split projects.
Do not edit provider tables by hand; regenerate via
`uv run python scripts/render_supported.py`.

Each harness publishes a **floor** (minimum identity and platforms) and
adapter-owned capability flags. Models and efforts are discovered at probe
from the installed CLI; each kind states which modes it applies, and a
mode a kind does not apply is rejected. Newer identities above the floor
are accepted, except where the floor is marked exact: a harness whose pinned
SDK brings its own runtime runs only that pair. `latest_verified` is advisory
only.

## Grok

- Adapter version: `2026.8.5`
- Floor: CLI `>= 1.0.0` on linux
- Latest verified: `1.0.98 (11c359439e88)` on linux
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
- Latest verified: `2026.10.22-27dcf5f` on linux
- Models and efforts are discovered at probe from the installed CLI.
- Modes: the values of the session's ACP `mode` config option, read at probe.
- ACP: v1

### Adapter capabilities

| Resume | Interrupt | Steer | Multi-interaction | Nested | MCP servers |
| --- | --- | --- | --- | --- | --- |
| yes | yes | no | yes | no | yes |

### Notes

- Live create/resume, permissions, model-family selection, parameter selection, and Agent/Plan/Ask selection proven on linux. Interrupt and multi-interaction are published for the same linux gate. Tested Cursor Agent releases 2026.08.04, 2026.08.11, 2026.08.25, and 2026.10.22 omit token usage from ACP, so the live gate is a strict expected failure on its token-usage check and runs every other step. Cursor Agent does not run RTK's hooks.json hook in ACP mode.

## Codex

- Adapter version: `2026.8.5`
- Floor: SDK `0.169.0` + `openai-codex-cli-bin` `0.169.0` (exact) on linux, win32
- Latest verified: `codex-openai-codex-0.169.0` on linux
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
- Floor: SDK `0.2.205` + CLI `2.1.358` (exact) on linux, win32
- Latest verified: `claude-agent-sdk-0.2.205-bundled-2.1.358` on linux
- Models and efforts are discovered at probe from the installed CLI.
- Modes: `default`, `acceptEdits` and `plan`, applied as the CLI's permission mode (`bypassPermissions` is `yolo`).

### Adapter capabilities

| Resume | Interrupt | Steer | Multi-interaction | Nested | MCP servers |
| --- | --- | --- | --- | --- | --- |
| yes | yes | yes | yes | no | yes |

### Notes

- Live create/resume/interaction proven on linux with SDK-bundled Claude Code CLI. Interrupt, multi-interaction and steer are published for the same linux gate. A steer goes to the CLI as a queued user message, which reaches the model after the next tool result, or as a native turn of its own (kept in the steered turn) when the turn ends first. The turn ends once each of its user messages (sent with their own uuid) is answered by a native turn's result (user_message_uuids) or reported dropped (cancelled, discarded or refused) in the CLI's command_lifecycle frames, which the adapter reads from the pinned SDK's raw message stream. Nested activity is not published: adapters do not emit activity_started. The SDK remains a pinned split dependency and always runs the CLI it bundles, so the floor is that pair. The queued steer was first verified on CLI 2.1.316; CLI 2.1.88's model ignored a queued message. Modes default, acceptEdits and plan set the SDK permission mode; bypassPermissions is reserved for yolo. Allow-for-session grants are scoped to the CLI session and never written to settings files.

## OpenCode

- Adapter version: `2026.8.5`
- Floor: CLI `>= 1.2.27` on linux, win32
- Latest verified: `opencode-1.19.5` on linux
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
- Floor: CLI `>= 0.10.2` on linux
- Latest verified: `prime-agent-0.10.2` on linux
- Models and efforts are discovered at probe from the installed CLI.
- Modes: none; any mode other than `default` is rejected (effort replaced it).
- Transport: JSONL RPC

### Adapter capabilities

| Resume | Interrupt | Steer | Multi-interaction | Nested | MCP servers |
| --- | --- | --- | --- | --- | --- |
| yes | yes | yes | no | no | no |

### Notes

- Uses Prime Agent's official JSONL RPC mode of the native build (0.10), run directly rather than through its npm launcher. Create, resume, steer, and interrupt are published for the linux live gate. The native build loads no extensions, so Prime Agent asks no structured questions; its one tool is a Python REPL.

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

## Antigravity

- Adapter version: `2026.8.5`
- Floor: CLI `>= 1.4.12` on linux
- Latest verified: `agy-1.5.14` on linux
- Models and efforts are discovered at probe from the installed CLI.
- Modes: the values of the session's ACP `mode` config option, read at probe: `default`, `accept-edits`, `auto` and `plan` on agy 1.5.14, none on 1.4.12. `accept-edits` and `auto` let agy approve edits (and, in `auto`, commands it judges safe, which bypass TTH's approval-only command guard) without asking TTH; `plan` hands its plan to an execution model that edits, so no mode is read-only.
- ACP: v1

### Adapter capabilities

| Resume | Interrupt | Steer | Multi-interaction | Nested | MCP servers |
| --- | --- | --- | --- | --- | --- |
| yes | yes | no | yes | no | yes |

### Notes

- Live create/resume, approvals, allow-for-session, structured questions, rules, MCP, per-turn model, effort, interrupt and multi-interaction proven on linux through agy acp, the CLI's ACP stdio server, on a Google login seeded through the gateway. Permissions arrive as session/request_permission with one-time allow and deny options; ask_question arrives as an elicitation/create form. Model, thinking level and (from agy 1.5) mode are ACP configuration options; agy 1.4.12 advertises no modes. ACP has no mid-turn message, so steer is not published.

## tth-harness

- Adapter version: `2026.8.5`
- Floor: CLI `>= 0.1.0` on linux, win32
- Latest verified: _none_
- Models and efforts are discovered at probe from the installed CLI.
- Modes: `code` (default, coding-agent tools and MCP) and `model` (tool-less inference).

### Adapter capabilities

| Resume | Interrupt | Steer | Multi-interaction | Nested | MCP servers |
| --- | --- | --- | --- | --- | --- |
| yes | yes | yes | yes | no | yes |

### Notes

- Built-in multi-provider coding-agent and model harness. Routes local providers (llama.cpp) and cloud providers (OpenAI, Anthropic, Google Gemini, Groq, OpenRouter) through the host provider relay so neither credentials nor host URLs enter the sandbox. Supports code mode (file/search/shell/MCP tools with pre-execution command guard and approvals) and model mode (tool-less inference).
