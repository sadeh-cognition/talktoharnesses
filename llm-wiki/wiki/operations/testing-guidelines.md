---
type: operation
title: Testing Guidelines
status: maintained
audiences:
  - developer
tags:
  - type/operation
  - audience/developer
last_verified: 2026-10-11
verified_against_commit: bc3e7f5f57c92f3e734a8340367f9d17d2e76ea4
---

# Testing Guidelines

The non-live suite covers unit, contract, property, e2e, packaging, and docs checks. Aggregate statement coverage for `talktoharnesses` must be at least 91 percent (migrations omitted). Do not add trivial assertions solely to move coverage.

Live gates are opt-in per provider, prove create/resume/advertised capabilities through the official HTTP client, and run the kind's split in its on-demand Docker sandbox (pre-build the image with deploy/build-splits.sh to keep gates fast). Provider executables and credentials belong to the split container. Enabled gates fail rather than skip when Docker, credentials, or floors are missing. Every provider gate also requires a pre-terminal `usage_updated` event with at least one positive token value for its successful create and resume turns. Do not mix live files into a unit pytest session.

The shared gate (`run_live_gate` in tests/live/helpers.py) makes each provider gate state its native question tool and how it applies RTK, and checks that it attaches MCP exactly when the kind advertises it. Beyond create and resume it proves, where the kind supports them: an RTK rewrite (hook kinds) or seeded RTK rules the model follows (Codex, Grok, Muse); a call to a loopback fake MCP server through the sandbox relay, with the relay restoring the bearer header; a structured question answered through the broker; a denied approval that stops the command while the turn completes; a per-turn model that applies to its turn and is restored afterwards, checked against the model the provider reports per message where it reports one; and a second harness with another effort. Snapshot: [Live testing: sandbox and infrastructure gates](../../raw/engineering/live-testing-sandbox-gates.md).

On 2026-10-11 the extended gate passed for Claude Code (0.1.53 with CLI 2.1.88), Codex 0.159.2, Grok 1.0.50 (default and yolo), OpenCode 1.18.19, Prime Agent 0.7.1 and Muse Code 1.4.4-R5419.1. Claude Code and OpenCode reported the switched model per message. Running the new steps exposed three adapter faults, fixed in the same change: Codex structured questions failed on a new `isBlocking` field, Grok's `config_option_update` after a model switch was rejected, and OpenCode hung an interrupted turn on `session.error`. The change also makes declined Codex commands report failure, publishes non-yolo Claude `AskUserQuestion` as a structured question, and applies per-turn models on Claude Code, Codex and Grok. The Cursor gate still fails in its create turn: Cursor Agent 2026.08.11 completed it without asking for the command's approval, the provider-side flake recorded before, and its usage limitation remains, so its new steps have not run live.

Credential-free infrastructure gates need only Docker and run in the live workflow's `infra` job on a GitHub-hosted runner: the sandbox gateway and derived-image gates, workspace setup, the echo split journeys, a proxy SIGKILLed mid-turn that must reattach to the surviving split session (and settle a turn whose split lost its session as `turn_lost_on_restart`), and the proxy image, which must translate host paths, reach gateways over `TTH_GATEWAY_NETWORK`, and recover an in-flight turn after a crash restarts it under the same worker id. The two proxy gates run the proxy out of process (tests/live/external_proxy.py) against the splits' echo adapters.

Performance tests measure package-owned database and event-delivery work only.

The Cursor live gate currently fails the token-usage assertion because verified
Cursor Agent releases omit usage from ACP. The gate remains strict so the
upstream limitation stays visible and no provider-omitted values are
synthesized.

Closed-loop coverage of adapter emit → interaction broker →
`answer_interaction` → turn continue, under a running command worker, is
proposed as an in-process orchestration harness. See
[Orchestration Interaction Test Harness](../analyses/orchestration-interaction-test-harness.md).
That suite is not in the tree at the inspected commit.

Muse Code `1.4.4-R5419.1` passed the whole extended gate, approvals after resume included. Muse Code `1.0.3-R2198.1` passes the live create/resume usage checks, but
approval delivery after resume can fail with MSP `-32603` and an approval
ledger durability-fence error. The error also reproduces with Meta's SDK
outside TTH and Docker after resuming a completed session. The adapter follows
the SDK's approval routing, decision deduplication, command identities, and
bounded non-admission retries. The live gate checks persisted answer-command
outcomes because interaction counts and turn completion can pass despite failed
delivery. `latest_verified` remains unset. Evidence: `tth-muse/README.md`,
`tth-muse/tests/test_muse.py`, and `tests/live/test_muse_sandbox_live.py`.

## Related

- [Orchestration Interaction Test Harness](../analyses/orchestration-interaction-test-harness.md)
- [Engineering orchestration interaction test harness source](../../raw/engineering/orchestration-interaction-test-harness.md)
- [Engineering live-testing source](../../raw/engineering/live-testing.md)
- [Live testing: sandbox and infrastructure gates](../../raw/engineering/live-testing-sandbox-gates.md)
- [Engineering token-usage live-testing addendum](../../raw/engineering/live-testing-token-usage.md)
- [Performance gates](performance-gates.md)
- [Development guidelines](development-guidelines.md)
- [Floor-and-probe compatibility](../capabilities/floor-and-probe-compatibility.md)
- [Report harness token usage](../requirements/report-harness-token-usage.md)
