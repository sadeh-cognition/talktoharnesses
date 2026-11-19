---
type: interface
title: Adapter Protocol
status: implemented
audiences:
  - developer
tags:
  - type/interface
  - capability/adapters
  - status/implemented
last_verified: 2026-11-19
verified_against_commit: 3ed2966
---

# Adapter Protocol

`HarnessAdapter` is a fixed asynchronous protocol: `probe`, `start`, `resume`, `submit`, `steer`, `interrupt`, `answer_interaction`, `events`, and `close`. Request and session types are frozen Pydantic models with no live process objects.

Remote adapters also implement `SplitStreamAdapter` (`providers/adapter.py`):
`import_seen`/`export_seen` for the native-replay dedupe sets, `split_cursor`
for the frame cursor committed with each event batch, `reattach` for
taking over a split session that outlived the proxy from that cursor,
`detach` (since 2026-11-12) for letting go of a session whose turn is in
flight when the proxy shuts down or loses its lease, without closing it, and
`shares_sandbox` (on the protocol since 2026-11-13) for telling which
sessions hold up an outdated sandbox. `reattach` raises the split's verdict
that nothing is left to continue from as a `DomainError`: `not_found`,
`invalid_cursor`, `conversation_busy`, or `protocol_error` for a split it
cannot reach.
`events` ends only when the session did: `RemoteHarnessAdapter` reopens a
stream that dropped without the split's end frame (see
[Split session reattach decision](../decisions/split-session-reattach.md)).

`HarnessSession` is an opaque handle (`conversation_id`, `binding_id`, `kind`, `native_session_id`, model/mode/effort, `session_model`, metadata). `session_model` is the model a turn naming none runs on, as the provider reports it (None when it named none), for adapters that track per-turn overrides (Codex, Grok, Muse, Prime Agent); the proxy records it on the binding and hands it back as `ResumeSessionRequest.session_model`, so a resumed session undoes an override the previous runtime ended on. A resume returns the model it settled on: the recorded one, or the reported one when the provider refuses to switch back to it, which the proxy records in its place. The proxy leaves null fields out of probe and session requests, and resumes without `session_model` when a split image built before it refuses the field. `StartSessionRequest` and `ResumeSessionRequest` carry the session's `WorkspaceGrant` under a sandbox policy for the kinds that apply one, Codex and Claude Code (None otherwise; see [Project sandbox policies](../requirements/project-sandbox-policies.md)). A Claude Code split image built before the field starts the session without one; a Codex image is refused with `sandbox_unavailable`, since it would find the grant's Git directories itself. Interaction requests carry a canonical payload plus provider correlation.

Adapters may also implement `ModelCallReader` (`tth_types.adapter`, since
2026-11-19): `turn_model_calls(session, turn_id)` reads back from the
harness's own session records what it sent its model on each call of an ended
turn, answered as a `TurnModelCallsReport`. Every split serves it at
`GET /v1/sessions/{sid}/turns/{turn_id}/model-calls` through
`tth_types.adapter.read_model_calls`, which answers `not_recorded` for an
adapter without it; only Codex reads its records so far.
See [Model call capture](model-call-capture.md).

Provider-specific types must not leak through this protocol.

## Related

- [Unified harness adapters](../capabilities/unified-harness-adapters.md)
- [Model call capture](model-call-capture.md)
- [Provider adapters](../architecture/provider-adapters.md)
- [Steer, interrupt, and switch harness](../requirements/steer-interrupt-and-switch-harness.md)
