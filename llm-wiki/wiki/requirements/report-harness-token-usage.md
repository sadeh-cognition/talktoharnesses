---
type: requirement
title: Report Harness Token Usage
status: partially-implemented
audiences:
  - product
  - developer
tags:
  - type/requirement
  - capability/adapters
  - status/partially-implemented
last_verified: 2026-12-12
verified_against_commit: d649ddde81650e9fc98a69460627cf56ef2e8e0e
sources:
  - raw/product/harness-token-usage-requirements.md
  - raw/engineering/live-testing-token-usage.md
  - raw/engineering/cursor-acp-token-usage-limitation.md
---

# Report Harness Token Usage

## Intent

Consumers can observe meaningful provider-reported token usage for successful
turns from every supported harness without interpreting native provider events.

## Current behavior

A `usage_updated` payload reports the turn's totals so far, never the increment
since the previous payload. A turn may therefore report many times, and each
report supersedes the one before it; that is what lets a consumer show a long
turn's tokens climbing and lets the persisted usage record be replaced rather
than accumulated. Providers whose native events report per-request usage are
accumulated by their adapter so the canonical payload keeps this meaning.

That accumulation is one machine, `tth_types.usage.TurnUsage`, which lives
beside the payload it produces rather than being re-implemented per adapter.
It sums per-request frames (`add`), takes figures that are already the turn's
own and supersedes the running total with them (`replace`), applies one rule
for what counts as a token value (a nonnegative integer), and closes a turn to
frames that trail its terminal figures. A category only some frames reported is
left absent rather than summed into an understated figure, and no category is
derived from another. Each adapter keeps only its own wire-shape mapping.

Since 2026-11-19 the cached-input field has one documented meaning, stated on
`UsageUpdatedPayload`, `UsageFields` and `TurnUsage` in tth-types:
`input_tokens` is all the input the turn sent, the part served from cache
included, and `cached_input_tokens` is that cached part, a subset of
`input_tokens` rather than an addition to it. A consumer can therefore read
the fields the same way for every kind. An adapter whose provider counts cache
reads apart from its input adds them back in its wire mapping before the
figures reach `TurnUsage`, which stays a pure accumulator.

Grok accumulates the per-response usage its live `_x.ai` `response_completed`
notification carries and is superseded by its `turn_completed` figures. Those
live frames count fresh input apart from cache reads where the terminal frame
counts input cache-inclusive, so the adapter adds cache reads back in and every
report a turn makes stays on one scale. They carry no total, so the running
reports omit that category until the terminal frame supplies it. Codex counts
per thread rather than per turn: the turn's totals are the difference between
the thread's running total and the reading taken before the turn's first
request, which a dropped or replayed notification cannot distort. Claude accumulates per-assistant-message usage while a turn runs, and its terminal
result supersedes that running total with per-model usage (`modelUsage`) aggregated
with a top-level `usage` fallback; the Anthropic per-message usage block carries no
total, so the running reports omit that category too. Because Claude Code's
`modelUsage` and `total_cost_usd` are session-cumulative across turns and across
`--resume`, `tth_types.usage.SessionUsageBaseline` subtracts the session's prior
totals on each turn so `usage_updated` and `cost_updated` report per-turn deltas
rather than re-reporting earlier turns (falling back to the reported figures if the
CLI resets its counters). The proxy accumulates committed per-turn usage and cost
onto `binding.session_usage` (including synthetic handoff seed turns via
`seed_candidate`) and forwards it on `ResumeSessionRequest.session_usage` /
`CreateSessionRequest.session_usage` so a resumed Claude process starts with the
right baseline (dropping the field with a warning if a stale split image rejects it).
Anthropic's `input_tokens`
(`inputTokens` in `modelUsage`) leaves out cache reads, which it reports as
`cache_read_input_tokens` (`cacheReadInputTokens`), so since 2026-11-19 the
Claude adapter reports `input_tokens` as the reported input plus the cache
reads, through `input_with_cache_reads` in `tth-types/src/tth_types/usage.py`,
which both the per-message path and the terminal result path (per model in
`modelUsage`, and the top-level fallback) call on the raw provider figures.
OpenCode's step `tokens.input` and Prime Agent's message `usage.input` leave
out cache reads too (each record's total is input plus output plus cache
reads), so their adapters add `tokens.cache.read` and `cacheRead` back through
the same helper. Cache creation tokens are not
added. Input Claude did not report stays unreported rather than being made up
from cache reads alone, and without a cache-read figure the reported input
stands. On a steered Claude turn, `modelUsage` deltas are computed from the
pre-turn session baseline rather than summed across queries, while top-level
fallback query usage is already canonical and summed across queries so no
query's cache reads are added twice. Before 2026-11-19 Claude's
`input_tokens` was its fresh uncached input. OpenCode aggregates unique
`step-finish` parts and reconciles message history before terminal. Prime Agent
aggregates assistant-message usage. Muse Code accumulates MSP per-completion
usage for the active turn and is superseded by the aggregate its terminal frame
reports. Antigravity reports the turn's tokens on the ACP prompt response
(`inputTokens`, `outputTokens`, `cachedReadTokens`, `totalTokens`), which the
Antigravity ACP normalizer maps when the turn ends. agy's `inputTokens` leaves
out cache reads (on the recorded agy 1.5.14 responses input, cache reads and
output add up to the total), so since 2026-12-10 the Antigravity normalizer
adds `cachedReadTokens` back through `input_with_cache_reads`. In the ACP
normalizers (Antigravity, Grok, Cursor) a count of 0 is reported as 0 (agy
1.4.12 reports `cachedReadTokens: 0` on every recorded response); before a code
review (2026-11-01) they read each field as the first truthy alias and reported
it as unknown. These seven providers produce the existing canonical
`usage_updated` payload before a successful turn terminal.

Because a turn reports many times, `tth.usage_observations` counts reports
rather than turns. Token volume is recorded separately, once per turn, when the
turn's terminal event arrives: `tth.turn_tokens` takes the last total the turn
reported, and `tth.token_cost` carries reported cost alone so the two are not
mixed in one distribution. A provider that reports no total has its input and
output added for that metric only; the canonical payload still omits it.

Grok, Claude, and Codex report while a turn runs; OpenCode, Prime Agent,
Antigravity, and Cursor report only once the turn ends. The ACP `usage_update` branch Grok's
normalizer inherits is not exercised by shipped Grok builds, and any
session-notification kind other than `response_completed` and `turn_completed`
that carries usage is logged rather than mapped, so a further signal is
discovered rather than silently dropped.

The Cursor adapter recognizes ACP `usage_update` notifications and
`PromptResponse.usage` terminal data, but verified Cursor Agent releases do not
send either form. Cursor turns therefore complete without a canonical usage
event.

The shared live gate requires meaningful usage for each provider's create and
resume turns. The Cursor gate currently fails that assertion. Categories
omitted by a provider remain absent, and existing transcripts are not
backfilled. The same holds for the 2026-11-19 cache-inclusive Claude input:
stored events and usage rows are not migrated and keep what Claude reported
(fresh uncached input); only turns run after the change report the canonical
meaning, so a consumer that reads older Claude turns still sees the earlier
figures.

## Gap

Cursor Agent's ACP transport does not currently populate
`PromptResponse.usage` or emit `usage_update`. Cursor staff confirmed the
missing response data as a bug for `2026.05.09-0afadcc` and the missing session
update as a feature gap for `2026.07.09-a3815c0`. TalkToHarnesses live checks
observed the same limitation on `2026.08.04-aaa8809`,
`2026.08.11-e8db854`, and `2026.08.25-3e8eec8`.

Two Claude figures are unverified against a live capture. Its terminal
`ResultMessage.usage` is assumed to aggregate the turn, which is what makes the
running per-message sum comparable to it; if that block instead reports a single
request, the running figure would climb past the terminal one. And
`cache_creation_input_tokens` is counted by neither the running reports nor the
terminal ones, so Claude's `input_tokens` is fresh plus cache-read input rather
than all billed input. Both are held as they are, consistently across the two
paths, until a live capture settles them.

The cache-inclusive meaning of `input_tokens` is documented in tth-types but is
not in the approved product source, which leaves categories optional and says
nothing about how they relate; adding it as an acceptance criterion needs human
approval. Claude, OpenCode and Prime Agent add their cache reads back
(2026-11-19), and Antigravity since 2026-12-10; their turns stored before then
keep input without them. Codex's thread totals (total equals input plus output, cached
below input) and Grok's terminal `turn_completed` figures are cache-inclusive;
Grok's running frames add cache reads back, but count cache reads as input when
the frame reports no input. How Muse Code's running `promptTokens` relates to
its cache reads is not established. Cursor reports no usage.

Headless `stream-json` token totals are not an ACP substitute for the existing
Cursor adapter. Because TalkToHarnesses does not synthesize provider-omitted
values, successful Cursor turns cannot yet satisfy the approved cross-provider
usage requirement.

## Acceptance criteria

- Grok, Cursor, Codex, Claude Code, OpenCode, and Prime Agent emit canonical
  usage for newly executed successful turns.
- Usage is attributed to the active turn and precedes its terminal event.
- Every payload reports the turn's totals so far, so a consumer replaces what
  the same turn reported before it and never adds successive payloads together.
- Every reported token value is a nonnegative integer and at least one value is
  positive; unsupported categories may remain absent.
- TalkToHarnesses does not synthesize missing token categories or add cost
  normalization as part of this requirement.
- Every provider live gate enforces the usage rule for its successful create
  and resume turns.

## Implementation evidence

- `tth-muse/src/tth_muse/harness/` (Muse Code MSP integration)

- `tth-*/src/tth_*/harness/` usage normalizers for Grok, Cursor, Codex,
  Claude, OpenCode, and Prime Agent
- `tth-cursor/src/tth_cursor/acp/normalizer.py` (Cursor ACP usage mapping)
- `tth-cursor/src/tth_cursor/harness/adapter.py` (terminal response usage)
- `src/talktoharnesses/domain/events.py` (`UsageUpdatedPayload`)
- `tth-types/src/tth_types/usage.py` (`TurnUsage`, `SessionUsageTotals`,
  `SessionUsageBaseline`, `add_session_usage`, and `input_with_cache_reads`)
- `tth-types/src/tth_types/adapter.py` and `tth-types/src/tth_types/split_api.py`
  (`ResumeSessionRequest.session_usage` and `CreateSessionRequest.session_usage`)
- `src/talktoharnesses/domain/models.py`, `src/talktoharnesses/domain/transitions.py`,
  `src/talktoharnesses/application/event_dispatcher.py`,
  `src/talktoharnesses/runtime/manager.py`, and
  `src/talktoharnesses/remote/adapter.py` (`binding.session_usage` accumulation
  across turns and handoff seeding, forwarded on resume with stale-split fallback)
- `tth-claude/src/tth_claude/harness/normalizer.py`,
  `tth-claude/src/tth_claude/harness/adapter.py`, and
  `tth-claude/src/tth_claude/service.py` (Claude cache-read input added back and
  session-cumulative `modelUsage`/`total_cost_usd` deltas via `SessionUsageBaseline`)
- `tth-opencode/src/tth_opencode/harness/normalizer.py` (`_record_usage`) and
  `tth-prime-agent/src/tth_prime_agent/harness/normalizer.py`
  (`_record_usage`): the same for OpenCode steps and Prime Agent messages
- `tth-antigravity/src/tth_antigravity/acp/normalizer.py` (`_usage_update`,
  Antigravity's cache-read input added back through `input_with_cache_reads`)
- `src/talktoharnesses/application/observability.py` (records each turn's tokens
  once, when its terminal event arrives, so repeated reports are not counted
  more than once)
- `tests/live/helpers.py` (shared create/resume usage gate)

## Test evidence

- `tth-muse/tests/test_muse.py`
- `tests/live/test_muse_sandbox_live.py`

- `tth-grok/tests/harness/test_normalizer.py`
- `tth-cursor/tests/acp/test_normalizer.py`
- `tth-codex/tests/harness/test_adapter.py`
- `tth-claude/tests/harness/test_normalizer.py`
  (`test_claude_input_includes_cache_reads_in_both_usage_blocks`,
  `test_result_model_usage_input_includes_cache_reads`,
  `test_a_steered_turn_adds_each_querys_cache_reads_once`),
  `tth-claude/tests/harness/test_usage.py`
  (`test_a_steered_turn_with_cumulative_model_usage_reports_turn_delta`,
  `test_multi_turn_session_emits_per_turn_deltas_for_model_usage_and_cost`,
  `test_resumed_normalizer_seeded_with_prior_usage_emits_exact_per_turn_deltas`,
  `test_counter_reset_below_seeded_baseline_never_emits_negative_usage_or_cost`,
  `test_steered_turn_final_result_without_usage_preserves_query2_live_usage_and_baseline`,
  `test_resumed_claude_adapter_emits_per_turn_usage_and_cost_deltas`), and
  `tth-claude/tests/test_split_api.py` (`test_resume_forwards_session_usage_to_adapter`)
- `tests/unit/domain/test_transitions.py`
  (`test_binding_accumulates_per_turn_session_usage_until_rotation_or_new_session`),
  `tests/unit/application/test_event_dispatcher.py`
  (`test_dispatch_folds_active_turn_usage_and_cost_into_binding_on_terminal`),
  `tests/unit/remote/test_remote_adapter.py`
  (`test_resume_sends_session_usage_and_retries_without_it_on_stale_split`), and
  `tests/runtime/test_runtime_manager.py`
  (`test_resume_forwards_recorded_session_usage_baseline`,
  `test_seed_candidate_captures_seed_turn_usage_and_cost_for_post_rotation_resume`)
- `tth-opencode/tests/harness/`
- `tth-prime-agent/tests/harness/`
- `tth-antigravity/tests/acp/test_antigravity_fixtures.py`
  (`test_the_recorded_1_5_14_session_normalizes_modes_usage_and_question`),
  `tth-antigravity/tests/acp/test_normalizer.py`, and
  `tth-antigravity/tests/harness/test_adapter.py`
  (`test_a_turn_streams_text_and_reports_the_prompt_usage`)
- `tests/unit/live/test_helpers.py`
- `tth-types/tests/test_usage.py`
- `tests/unit/application/test_observability.py`
- `tests/live/test_grok_sandbox_live.py`, `test_cursor_sandbox_live.py`,
  `test_codex_sandbox_live.py`, `test_claude_sandbox_live.py`,
  `test_opencode_sandbox_live.py`, and `test_prime_agent_sandbox_live.py`
- Cursor live verification on `2026.08.04-aaa8809`,
  `2026.08.11-e8db854`, and `2026.08.25-3e8eec8` fails at the shared
  pre-terminal `usage_updated` assertion.

## Related

- [Unified harness adapters](../capabilities/unified-harness-adapters.md)
- [Provider adapters](../architecture/provider-adapters.md)
- [Conversation event](../domain/conversation-event.md)
- [Testing guidelines](../operations/testing-guidelines.md)
- [Compatibility and adapters](../maps/compatibility-and-adapters.md)
- [Cursor ACP token-usage limitation](../../raw/engineering/cursor-acp-token-usage-limitation.md)
