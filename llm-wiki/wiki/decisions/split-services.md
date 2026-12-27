---
type: decision
title: Split Services Architecture
status: implemented
audiences:
  - developer
tags:
  - type/decision
  - audience/developer
last_verified: 2026-11-17
verified_against_commit: 132a8e9f725ac4681d3e3ab117d192ad33a08440
sources:
  - raw/product/split-service-runtime-ownership.md
  - raw/engineering/adr-0008-split-session-reattach.md
  - raw/engineering/adr-0009-proxy-restart-keeps-turns.md
---

# Split Services Architecture

The monolith was split at the `HarnessAdapter` seam in commit `4764402`.

## Decision

- `talktoharnesses` becomes **tth-proxy**: client-facing API, persistence,
  auth, orchestration, and generic remote-adapter lifecycle. Provider adapters,
  probes, and compatibility logic live in the splits. The client-facing
  `/api/v1` contract and `client.py` are unchanged.
- Each harness kind lives in a top-level project directory (`tth-grok`, `tth-cursor`,
  `tth-codex`, `tth-claude`, `tth-opencode`, `tth-prime-agent`): a thin
  Django + Ninja service exposing the adapter operations as an identical
  HTTP+SSE API (`/v1/probe`, `/v1/sessions`, per-session turns/steer/
  interrupt/answers/terminate, and one SSE event stream), running in a
  a Docker sandbox the proxy spawns on demand, tracks in its database, and reuses.
- **tth-types** is the single shared package and holds schemas only: the wire
  models, enums, `DomainError` contract, adapter protocol, process events, and
  the split API bodies/frames. Non-schema code shared between splits (ACP
  JSON-RPC machinery, the process supervisor, path checks) is duplicated into
  each split that needs it; a second shared package was explicitly rejected.
  `scripts/check_split_drift.py` (run by the static CI gate) diffs every
  vendored module across the splits after normalizing the per-split package,
  kind, and executable tokens, so the copies cannot drift silently. It also
  requires each split's `tests/test_streaming_contract.py`,
  `tests/test_probe_handoff.py` and `tests/test_deadline.py`, so a new split cannot leave them out;
  `tests/test_streamed_text.py` is vendored like the other shared tests, and
  `shared/streamed_text.py`, `shared/probe_handoff.py`, `shared/deadline.py`, (in the ACP splits)
  `acp/text_streams.py` and (in Cursor and Antigravity) `runtime/discovery.py` are shared modules. tth-types also holds
  `stream_contract`, a test-time definition of the streaming contract the
  splits' tests check, which no service imports, and the logic that reads or
  fills its schemas and must give one answer everywhere: `turn_model`,
  `turn_failures` and `usage`. Since 2026-12-26 that includes the constructors of
  the `DomainError`s several splits raise (`incompatible`, `unsupported_setting`,
  `conflicting_settings`, `process_limit_error`) and `require_offered`, the check that
  raises `unsupported_setting`, and since 2026-12-27 `offered_settings`, which reads the models,
  modes, efforts and tiers on offer from probed capabilities, and what counts as the default mode. The proxy and the splits each had a copy of
  the last one, which the drift check did not compare, and the copies had come to
  disagree on Cursor's default model. How a harness is asked what it offers stays
  in its split.
  `tth-prime-agent` speaks JSONL rather than ACP JSON-RPC and vendors only the
  frame decoder from the ACP package.

## Consequences and accepted trade-offs

- The proxy drives every kind through one generic `RemoteHarnessAdapter`
  (httpx + SSE). Native-dedupe deltas ride on each SSE frame so
  `export_seen` stays an in-memory call; seen sets are imported into the
  split before `resume` so replay dedupe happens at the source.
- The split's supervised process is mirrored by `RemoteProcessHandle`
  (process SSE frames; terminate over HTTP), keeping the runtime manager's
  lifecycle pump and process-record persistence.
- A dropped event stream detaches the split session for
  `TTH_SPLIT_DETACH_GRACE_SECONDS` (default 120) with its sent frames retained.
  A restarted proxy reattaches with `GET /v1/sessions/{sid}/events?after=<id>`
  from the frame cursor committed with its events, and the turn continues
  ([ADR 0008](../../raw/engineering/adr-0008-split-session-reattach.md)). When that
  fails, recovery settles the turn as `turn_lost_on_restart`: a fresh split
  session from a native resume never continues a turn begun before it.
  Since 2026-11-12 a graceful proxy shutdown and a worker that loses its
  lease detach from a turn in flight too, instead of closing its session,
  a stream that drops mid-run is reopened after the last frame read, and a
  sandbox whose split holds sessions is not replaced
  ([ADR 0009](../../raw/engineering/adr-0009-proxy-restart-keeps-turns.md);
  see [Split session reattach decision](split-session-reattach.md)).
- Split sessions are in-memory; a split restart loses them by design.
- The proxy↔split link uses a shared-secret header (`X-TTH-Split-Token`),
  not JWT; the proxy is a trusted client and receives raw error messages.
- Version advisories are computed by the split at probe time; the proxy caches
  them in-process, so capability reads report no advisory after a proxy
  restart until the next probe.
- Each split owns its compatibility JSON. The workspace-level
  `scripts/render_supported.py` aggregates those documents into
  `SUPPORTED_HARNESSES.md`; the proxy package contains no renderer.
- Sandbox lifecycle can contain narrowly scoped credential setup required for
  deployment: per-kind host credential files are seeded into the managed home
  volume at container creation. This is not provider adapter or protocol logic.
- Sandbox lifecycle also runs a working directory's repo-declared
  `.tth/setup.sh` before a session starts there, from the proxy over
  `docker exec`; see the
  [sandbox toolchain hygiene decision](sandbox-toolchain-hygiene.md).
- Executable-scoped approval rules still resolve against the proxy host
  filesystem, while launch snapshots record container paths; such rules only
  match when the path exists identically on both sides.
- Working directories must live under the bind-mounted projects dir
  (identical path on host and container).

## Related

- [Runtime isolation decision](runtime-isolation.md)
- [Split session reattach decision](split-session-reattach.md)
- [Sandbox toolchain hygiene decision](sandbox-toolchain-hygiene.md)
- [Runtime isolation architecture](../architecture/runtime-isolation.md)
- [System context](../architecture/system-context.md)
- [Provider adapters](../architecture/provider-adapters.md)
- [Approved split runtime ownership](../../raw/product/split-service-runtime-ownership.md)
