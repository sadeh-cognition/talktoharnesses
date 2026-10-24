---
type: operation
title: Testing Guidelines
status: maintained
audiences:
  - developer
tags:
  - type/operation
  - audience/developer
last_verified: 2026-10-23
verified_against_commit: b09af56f83643f0ebdc817819874bf03f103e1f9
---

# Testing Guidelines

The non-live suite covers unit, contract, property, e2e, packaging, and docs checks. Aggregate statement coverage for `talktoharnesses` must be at least 91 percent (migrations omitted). Do not add trivial assertions solely to move coverage.

Live gates are opt-in per provider, prove create/resume/advertised capabilities through the official HTTP client, and run the kind's split in its on-demand Docker sandbox (pre-build the image with deploy/build-splits.sh to keep gates fast). Every live gate drives the proxy image as a container (tests/live/external_proxy.py), built from the working tree once per session: one proxy per test, with its own network, loopback port, SQLite database, sandbox state and workspace. A provider gate mounts the directory of the kind's host login and passes the container no API key; a failed test prints the tail of the proxy's log. Before 2026-10-17 the gates ran the proxy in the test process. Provider executables and credentials belong to the split container. Enabled gates fail rather than skip when Docker, credentials, or floors are missing. Every provider gate also requires a pre-terminal `usage_updated` event with at least one positive token value for each successful turn it checks. A turn without one is recorded and the gate raises `MissingUsage` at the end when no step failed, so a kind whose provider omits usage still runs the whole gate; that kind's gate is `xfail(strict=True, raises=MissingUsage)`, so any other failure stays a failure and the marker fails once the provider reports usage. Do not mix live files into a unit pytest session.

The shared gate (`run_live_gate` in tests/live/gate.py) makes each provider gate state its native question tool, how it applies RTK, the exact capabilities its probe must advertise (so a capability change fails the gate until the gate is updated), whether the provider reports the model per message, whether its approvals carry a normalized action for rules, and, where the kind advertises modes, a restrictive mode with the tool it must block. Every step is recorded as verified, unverified (it ran but the provider gives no evidence), skipped with the reason, or failed with the error and the live-test line that raised it, and the live conftest prints those reports at the end of every run, `-q` included. Each step must reach at least its pinned outcome, the way `features` pins the capabilities: verified unless the gate pins it lower in `pinned_outcomes`, with the per-turn model pinned at unverified where the provider reports no message model. A step below its pin fails, a step above it passes, and a pin naming a step that never ran fails; before 2026-10-23 a step that dropped from verified to skipped left the gate green. Only a failure while creating and probing the harness stops the gate: after any failed step (`GateSteps` in tests/live/gate.py) it cancels the conversation's queued prompts, interrupts its running turn, waits until it is idle, reopens the event stream after the settled sequence and runs the remaining steps, reporting steps that need a failed step's result as not run: the resumes without a create session, and every later step that runs turns once the conversation does not settle (settling retries transient errors and waits out leftover background activity) or two steps in a row time out. The gate then raises `GateFailures`, an exception group with each failure noted with its step, so a provider fault early in the gate no longer hides the steps after it. Beyond create it proves: an RTK rewrite (hook kinds) or seeded RTK rules the model follows (Codex, Grok, Muse); a warm resume (runtime closed) and a cold one (`release_sandbox=true`: the container goes, the volumes stay), each of which must recall a token from the create turn; a call to a fake MCP server on the host, which the proxy container reaches as `host.docker.internal`, through the sandbox relay, with the relay restoring the bearer header; a structured question answered through the broker; a denied approval that stops the command while the turn completes; `allow_session`, which must cover the same command again and must not reach a new conversation in the same scope; `cancel`, which must end the turn interrupted; an allow and a deny rule that resolve a repeated request automatically, with an audit naming the rule; a per-turn model that applies to its turn and is restored, checked against the model the provider reports per message where it reports one; a steer whose fresh token must appear in the steered turn's own reply, sent once the provider streams output, with a `turn_steering` event and no turn queued in its place (kinds with steer; before 2026-10-23 the step passed once the busy turn completed, which it does on its own); prompts queued, cancelled and edited behind a running turn (kinds without steer); a transcript import and a same-kind harness switch, whose seeded sessions must recall the token; a restrictive mode that blocks a write without asking; and a second harness with another effort. Snapshots: [Live testing: step reports and extended provider gates](../../raw/engineering/live-testing-step-report-gates.md) and [Live testing: gates that run past failed steps](../../raw/engineering/live-testing-step-failures.md).

On 2026-10-11 the extended gate passed for Claude Code (0.1.53 with CLI 2.1.88), Codex 0.159.2, Grok 1.0.50 (default and yolo), OpenCode 1.18.19, Prime Agent 0.7.1 and Muse Code 1.4.4-R5419.1. Claude Code and OpenCode reported the switched model per message. Running the new steps exposed three adapter faults, fixed in the same change: Codex structured questions failed on a new `isBlocking` field, Grok's `config_option_update` after a model switch was rejected, and OpenCode hung an interrupted turn on `session.error`. The change also makes declined Codex commands report failure, publishes non-yolo Claude `AskUserQuestion` as a structured question, and applies per-turn models on Claude Code, Codex and Grok. The Cursor gate still fails in its create turn: Cursor Agent 2026.08.11 completed it without asking for the command's approval, the provider-side flake recorded before, and its usage limitation remains, so its new steps have not run live.

On 2026-10-12/13 the extended gate passed end to end for Claude Code (CLI 2.1.88), Codex 0.159.2, Muse Code 1.4.4-R5419.1, Prime Agent 0.7.1 and yolo Grok 1.0.50, and every infrastructure gate passed. OpenCode 1.18.19 verified every step through transcript import across runs; its free model sometimes loops on the RTK turn and stalls, and the switch, whose seed timed out before the seed got its own budget, has not been rerun to completion since. The default Grok gate stops at `allow_session`: in that step's fresh conversation Grok ran the command without asking for approval, in every run, although the same command asked in the main conversation; the cause is not established. With its RTK step off, the Cursor gate verified create and the warm resume, then timed out starting the cold-resumed session in the fresh container; Cursor Agent does not run its `~/.cursor/hooks.json` RTK hook in ACP mode (it does in print mode), so the RTK rewrite step fails on Cursor. Running the new steps exposed and fixed: Claude Code's `allow_session` and `cancel` (and its unenforced modes), OpenCode's and Muse's `cancel`, missing normalized actions on Claude Code, OpenCode and Muse, kinds that ignored or never advertised modes, the approval-time command guard that never matched a one-element argv, OpenCode's denied `/inference/v1` route, version conflicts surfacing as `409` on submit, edit, cancel and resolve and marking delivered answers unknown, the unframed handoff seed and its 60 s budget, and Cursor turns that came back empty after a resume.

On 2026-10-23 the first runs with steer evidence and pinned outcomes passed Codex 0.159.2's steer, and failed the steer on Prime Agent 0.7.1 and Muse Code 1.4.12-R6909.1: both run a steer that arrives with no tool call left as a run of its own after the steered one ends, and both adapters ended the TTH turn at the first end, so Prime Agent's reply landed on the next turn and Muse's was dropped. With the adapters holding the turn for the steer's run, both gates passed end to end the same day. The steer prompt asks for a change of plan and the token as a code; Claude Code refused the earlier "stop and reply with only this token" as a prompt injection. The Claude Code gate (CLI 2.1.88), which now publishes steer, passed end to end with it. The runs also set pins: Muse's approvals offered neither `allow_session` nor deny, and Codex's `read_only` mode (like Cursor's `ask` mode) can be unverified when the model does not try the write.

Credential-free infrastructure gates need only Docker and run in the live workflow's `infra` job on a GitHub-hosted runner: the sandbox gateway and derived-image gates, workspace setup, the echo split journeys, a switch from the Claude Code split to OpenCode's across sandbox scopes and images (each split's echo adapter named by `TTH_SPLIT_ADAPTER_FACTORY_<KIND>`), a proxy SIGKILLed mid-turn that must reattach to the surviving split session (and settle a turn whose split lost its session as `turn_lost_on_restart`), and the proxy image, which must translate host paths, reach gateways over `TTH_GATEWAY_NETWORK`, and recover an in-flight turn after a crash restarts it under the same worker id. The two proxy gates crash the proxy container, against the splits' echo adapters: the restart gate replaces it with a new container, whose new worker id must wait out the dead one's SQLite lease, and the smoke gate restarts the same one.

Performance tests measure package-owned database and event-delivery work only.

Cursor Agent omits token usage from ACP, so the Cursor gate is a strict
expected failure on `MissingUsage`: it runs every other step, and no
provider-omitted values are synthesized.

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
- [Live testing: step reports and extended provider gates](../../raw/engineering/live-testing-step-report-gates.md)
- [Live testing: gates that run past failed steps](../../raw/engineering/live-testing-step-failures.md)
- [Live testing: the gates drive the proxy container](../../raw/engineering/live-testing-proxy-container.md)
- [Live testing: steer evidence and pinned step outcomes](../../raw/engineering/live-testing-steer-and-pins.md)
- [Engineering token-usage live-testing addendum](../../raw/engineering/live-testing-token-usage.md)
- [Performance gates](performance-gates.md)
- [Development guidelines](development-guidelines.md)
- [Floor-and-probe compatibility](../capabilities/floor-and-probe-compatibility.md)
- [Report harness token usage](../requirements/report-harness-token-usage.md)
