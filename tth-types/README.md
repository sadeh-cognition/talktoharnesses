# tth-types

Shared wire schemas for the talktoharnesses proxy (`tth-proxy`) and the per-harness
split services (`tth-grok`, `tth-cursor`, `tth-codex`, `tth-claude`, `tth-opencode`,
`tth-prime-agent`).

Schemas only: frozen pydantic v2 models, wire-stable enums, and the `DomainError`
error contract. No runtime logic lives here — process supervision, adapters, and
protocol machinery belong to the split services; orchestration and persistence
belong to the proxy. Runtime logic the splits share is vendored into each of them
(`shared/`, kept identical by `scripts/check_split_drift.py`).

The one exception is `stream_contract`, a test-time definition: the checks every
split's tests run against its normalizer. No service imports it.

Modules:

- `tth_types.base` — shared pydantic config (`FROZEN`), UTC datetime handling, ID aliases
- `tth_types.enums` — wire-stable enumerations (`HarnessKind`, `ErrorCode`, statuses)
- `tth_types.errors` — `DomainError` with stable codes, and the errors several splits raise
- `tth_types.public_messages` — the message a client is shown for a code and its details
- `tth_types.harness` — harness configuration, capabilities, launch snapshot, interaction payloads
- `tth_types.offered_settings` — the models and modes a harness offers, and the efforts and
  service tiers a selected model does, read from the capabilities, and the refusal of others
- `tth_types.events` — canonical conversation event envelope and payload union
- `tth_types.adapter` — the `HarnessAdapter` protocol and its request/session models
- `tth_types.process` — process-local lifecycle events
- `tth_types.split_api` — HTTP request/response bodies and SSE frames of the split service API
- `tth_types.stream_contract` — the streaming checks every split's
  `tests/test_streaming_contract.py` runs against its normalizer: text and reasoning
  reach the consumer as deltas, once, and append to the completed text
