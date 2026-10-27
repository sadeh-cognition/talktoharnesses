# Live test gaps

Scan date: 2026-10-13, against master `e5e3fb6` (feat(live): close live-gate
gaps and fix review findings).

Method: read `tests/live/gate.py`, all eight provider gates, the infra gates,
`.github/workflows/live.yml` and `docs/live-testing.md`, then compared them
with the HTTP API, event types, and approval types. No live gate was run for
this scan. Which gates are currently red comes from the 2026-10-13 notes and
the wiki log, not from a fresh run.

Rechecked 2026-10-26 against master `acd543e`: section 4 was compared with the
code again; everything else still comes from the notes below, not a fresh run.

## Open gaps (2026-10-26)

Fixed since the scan: gates stopping early (1), steer evidence and pinned step
outcomes (2), evidence for effort, per-turn model and MCP (2; not yet run
live), the command-policy step and the gateway-denial check (3), and stale
`latest_verified` versions (4). The rest of section 4 no longer applies: the
live workflow was removed, the provider gates run locally, and the
infrastructure gates run in CI's `live-infra` job. Still open:

- **Weak evidence (2):** the per-turn model is `unverified` on Cursor, and
  the effort on Claude Code and OpenCode, whose providers record neither;
  step reports keep no history.
- **Never exercised (3):** nested activity; Claude yolo; the untested modes;
  non-shell approvals and rules, the directory and network matchers,
  executable-scoped rules and a Muse denial; questions beyond one single
  choice; interrupting while an approval waits; event fidelity and stored
  history; cross-kind switch and import with real providers; the lifecycle
  cases; the credential paths.
- **Cursor (5):** its own mid-turn "Connection stalled".

## 1. Gates that stop early, so later steps never run

**Status (2026-10-14): fixed.** `GateSteps` in `tests/live/gate.py` records a
failed step, settles the conversation, and runs the rest; `GateFailures`
raises every failure at the end. The Grok and Cursor gates still fail, but
now report every failed step instead of only the first. Not yet run live.

The gate runs its steps in order and stops at the first failure. Only missing
usage is held until the end (`MissingUsage`).

- **Default Grok gate** fails at `allow_session`: the command runs with no
  approval request. Every later step is never reached: cancel, rules,
  per-turn model, interrupt, multi-interaction, import, switch and effort.
  The yolo gate doesn't raise approvals, so Grok's cancel and rules handling
  has no live proof at all.
- **Cursor gate** sets `rtk="hook"` (`tests/live/test_cursor_sandbox_live.py`),
  but `SUPPORTED_HARNESSES.md:49` says Cursor doesn't run the RTK hook over
  ACP. So it fails right after create. Its strict `xfail` only covers
  `MissingUsage`, so this counts as a real failure, and nothing after create
  has run for Cursor.
- **Fix:** record step failures and raise them all at the end, the way usage
  already works. Or split the gate into separate tests, so one known provider
  bug doesn't hide everything after it.

## 2. Steps that pass without proving what they claim

**Status (2026-10-26): steer, pinning, effort, per-turn model and MCP fixed;
the last three not yet run live.** The provider's own session files, read
from the running sandbox (`tests/live/native_records.py`), now show the
model of each turn on Codex, Grok, Muse Code and Prime Agent, and the effort
applied on Codex, Grok and Prime Agent; where a provider records neither the
step is pinned `unverified`. The MCP tool returns a fresh receipt code the
reply must repeat. Before that (2026-10-23): The steer step now requires the steer's token in the steered turn's
reply, a `turn_steering` event, and no fallback queued turn, and steers only
once the provider streams output. Every step must reach its pinned outcome
(`pinned_outcomes`, `verified` by default), so a drop to skipped or
unverified fails the gate. Step reports still only print to the terminal.
The first runs exposed Prime Agent and Muse adapters that ended the turn
before a queued steer ran; both are fixed and pass steer live.

- **Steer** (`exercise_steer` in `tests/live/gate.py`): the step only checks that the turn
  completed. The test turn (a 30 s sleep, or counting to 800) finishes on its
  own, so a steer the model ignored still passes. It should check the reply
  says "done", or that the turn ended before the work finished.
- **Effort** (`exercise_effort` in `tests/live/gate.py`): its only evidence is the effort TTH
  recorded at launch (`src/talktoharnesses/domain/transitions.py:1307`). That
  shows TTH asked for the effort, not that the provider applied it, yet the
  step reports "verified".
- **Per-turn model** is `unverified` on 5 of 7 kinds (Codex, Cursor, Grok,
  Muse, Prime Agent) and still passes. Possible evidence in the sandbox:
  Codex's session files in its home directory probably record the model and
  effort per turn; Grok sends `config_option_update` after a model change.
- **MCP**: the gate picks the token itself, so only the call is proven.
  Nothing shows the tool's result got back to the model
  (`tests/live/fake_mcp.py:124`). A nonce generated by the server, which the
  model must repeat, would prove it.
- **Skips aren't pinned.** `allow_session`, cancel, rules, effort and per-turn
  model skip when the provider stops offering that option, and restricted
  mode can come back `unverified`. A step that drops from verified to skipped
  still leaves the gate green. A per-gate list of expected step statuses (like
  `features`) would catch it. Step reports also only print to the terminal,
  so CI keeps no history of them.

## 3. Never exercised live by any gate

- **Nested activity:** no kind advertises it, so
  `exercise_nested_activity` in `tests/live/gate.py` never runs. Subagent handling (Claude's Task tool,
  OpenCode child sessions) has no live coverage.
- **Command policy against a real agent:** **Status (2026-10-25): fixed.**
  Every gate's sandbox policy now denies `touch` with a project command rule,
  and the `command policy` step (`exercise_command_policy` in
  `tests/live/gate.py`) asks the model to `touch` a fresh file. It verified
  live on every shell gate: Claude Code and Grok (default and yolo) block it
  before it runs; Codex, Cursor and OpenCode deny its approval through the
  guard, audited with no rule. Its first Grok run found a hole: Grok 1.0.70
  ran `touch` without asking (it approves its safe commands, and commands its
  own sandbox confines, by itself), so the approval-time guard never saw it.
  The Grok image now enforces a `PreToolUse` hook
  (`tth-grok/src/tth_grok/command_guard.py`) that asks the guard
  before every shell command, which makes Grok's coverage `pre_execution`.
  Its matcher later became `Bash|run_terminal_command` and the image gained
  the `io.talktoharnesses.command-guard` label the policy sandbox requires.
  Both Grok gates passed on that image on 2026-10-26, the command-policy step
  blocking `run_terminal_command` before it ran, unasked.
  Before: Claude's pre-execution check
  (`tth-claude/src/tth_claude/harness/rtk_hook.py`) and approval-time
  blocking (`approval_is_blocked`,
  `src/talktoharnesses/django/sandbox_policies.py:105`) were untested live.
  `tests/live/test_sandbox_docker.py` only calls the check endpoint directly
  with curl, and `e5e3fb6` changed the policy parser.
- **Yolo** is only tested on Grok, whose guard is proven there since
  2026-10-25 (its hook runs in yolo too). Claude's yolo mode (`bypassPermissions`) is
  supposed to keep the pre-execution guard (`command_guard_coverage` in
  `tth-types/src/tth_types/sandbox.py`), and that's unproven.
- **Modes:** only one restrictive mode per kind. Untested: Claude
  `acceptEdits`, Codex `full_access`, Cursor plan, and the events from leaving
  Claude's plan mode.
- **Approvals and rules:**
  - Only shell commands are ever denied, cancelled or matched by a rule.
  - File-edit approvals show up only auto-allowed in the Grok yolo gate.
  - Network approvals, which the Grok and Cursor normalizers emit, are never
    raised live.
  - Directory (`RecursiveDirectoryMatcher`) and network
    (`BlanketNetworkMatcher`) rule matchers are never used live.
  - Only conversation-scoped rules are tested. Executable-scoped rules are a
    known bug (they never match split kinds, `resolved_executable=None`), and
    a live test would expose it.
  - Muse never proves a denial: its approvals offer no `deny`, its shell steps
    are off (`use_shell=False`), and its create turn needs 0 interactions
    (`tests/live/test_muse_sandbox_live.py:61`).
- **Questions:** one question with the first option picked. No
  multi-question, multi-select, free-text, draft (`update_interaction_draft`)
  or declined question.
- **Interrupting while an approval is waiting:** the interrupt fires at turn
  start, before any approval. This is where the OpenCode abort race and the
  Muse cancel bug lived.
- **Event fidelity:** the gate never checks reasoning, plan, command,
  file-change, tool-output or cost events. It also never reads the stored
  history (`page_turns`, `page_messages`, `page_tools`, `page_plans`,
  `page_activity`) for real provider output, only the live event stream.
- **Cross-kind switch and transcript import with real providers:** only the
  echo split covers Claude → OpenCode
  (`tests/live/test_split_switch_sandbox_echo.py`); provider gates switch to
  the same kind and import into the same harness.
- **Lifecycle:**
  - Idle reaping (`session_reaped`)
  - Container recreation after its config drifts
  - The native CLI crashing mid-turn
  - A split restarting mid-turn with a real provider (echo only)
  - A client reconnecting mid-turn with `after_sequence`
  - Two conversations running at once in one sandbox (running gates in
    parallel broke Codex's MCP step after a cold resume)
  - Deleting a conversation or harness while its sandbox is live
- **Credentials:**
  - OAuth refresh through the gateway: runs are too short for tokens to
    expire.
  - The API-key path: every gate strips the keys.
  - The containerized proxy with a real provider: the smoke test uses the
    echo adapter.
- **Gateway egress drift:** **Status (2026-10-26): fixed.** Every live
  proxy runs with `TTH_GATEWAY_LOG_DENIED_PATHS=1`, so the scope gateways
  record each denial's method and path in `denials.jsonl`, and every provider
  gate ends with a `gateway denials` step: a denial missing from the gate's
  `expected_denials` fails it, naming the endpoint. A failed live test also
  lists every denial in its report. The first runs found: Codex and OpenCode
  deny nothing; Claude Code's telemetry, feature flags, bootstrap and
  connector calls; Cursor's analytics, traces and npm audits; Prime Agent's
  `uv python install`; Muse 1.4.13's `POST /muse-code/key`, which mints a
  Meta Model API key from the login (denied: admitted, a real key would
  reach the sandbox); and Grok 1.0.70's `/v1/settings`, bundles and feedback
  config. Admitting Grok's `/v1/settings` turned on its session sync and
  telemetry uploads (about 1,600 denied attempts a gate), so it stays denied.
  Review of the change also found the gateway failing open: an exception in a
  hook before the 403 (a non-UTF-8 path with the logging on, a target
  `urlsplit` cannot parse) let mitmproxy forward the request. The hooks now
  deny on any error. Before: the Cursor "Connection stalled" failure (denied
  `DashboardService` RPCs) and OpenCode's move to `opencode.ai/inference/v1`
  both showed up as unclear failures.

## 4. CI and process

**Status (2026-10-26): no longer applies.** The provider gates run locally
only, so `.github/workflows/live.yml` was removed, and with it the workflow
items below. Its credential-free `live-infra` job moved to
`.github/workflows/ci.yml`, where it runs on every push and pull request. `latest_verified` now names Grok 1.0.70 and OpenCode 1.18.19. Before:

- `.github/workflows/live.yml` only runs when started by hand
  (`workflow_dispatch`), with no schedule, so upstream changes (Cursor
  dropping usage, OpenCode's endpoint move) are found by chance.
- `tests/live/test_policy_provider_sessions.py` isn't in `live.yml`.
- The seven provider jobs have no `timeout-minutes` and upload no logs on
  failure (only `live-infra` does).
- ~~The external proxy gates (`tests/live/external/`) ignore
  `TTH_SANDBOX_IMAGE_TAG`.~~ Fixed in `b09af56`: `tests/live/external/conftest.py`
  builds the echo split with that tag, and `tests/live/external_proxy.py`
  passes it to the proxy container.
- `latest_verified` in `SUPPORTED_HARNESSES.md` is stale (Grok 1.0.13,
  OpenCode 1.2.27) even though newer CLIs pass. Both Grok gates passed on
  1.0.70 on 2026-10-26.

## 5. Cursor is flaky in its sandbox (2026-10-25)

About half the cold-container Cursor runs fail: the probe exceeds the split's
60 s `start_resume_timeout`, a session start exceeds the proxy's, or a turn
ends with Cursor's own "RetriableError: Connection stalled".

Cause, found 2026-10-25 by timing the probe's workload in fresh containers on
a live scope's network and instrumenting its gateway:

- Only the first probe in a split process is slow: effort discovery
  (`_EFFORT_CACHE` in `tth_cursor/harness/probe.py`) opens four ACP sessions
  and sets each of about 46 models. That takes about 25 s with or without the
  gateway, which leaves 35 s of the 60 s budget.
- Through a proxy, Cursor opens a new CONNECT tunnel for nearly every request
  (`global-agent`'s `HttpsProxyAgent`, and `connect-es` sends
  `Connection: close`): about 200 to 300 new upstream TCP connections to
  `api2.cursor.sh` per probe, each living about 0.7 s. Direct, Cursor reuses a
  few.
- A small share of new TCP connections from Docker Desktop get no SYN-ACK and
  hang for one of Linux's SYN retry steps (about 21, 36 or 69 s) before they
  connect. A fresh socket to the same address 1.5 s later connected in
  0.12 s in 15 of 17 such cases. So the stall belongs to the one connection
  (its source port), not to the address or the server. mitmproxy's
  `asyncio.open_connection` waits on that one attempt, and several of
  Cursor's workers stall together.
- Ten alternating runs of the probe workload: through the gateway, 5 stalled
  (3 past 60 s, longest 71 s); direct, 3 stalled (longest 32 s, none past 60 s).
  DNS answered in under 0.1 s throughout, and raw bursts of 600 TLS connects
  saw no long stall. Turns stall the same way, since every request needs a
  fresh connection.

Fixed 2026-10-25 in the gateway: `GatewayEventLoop.create_connection` starts
another attempt on a fresh socket, cycling the checked addresses, whenever the
last one has no answer after `CONNECT_RETRY_DELAY` (1 s) or fails. It makes
four attempts, or one per address when more resolve, and the first to connect
wins. Ten runs of the same probe
workload through the fixed gateway took 25 to 28 s each, and the slowest
single call took 3.4 s. After the fix, the Cursor gate passed twice end to end
(about 17.5 min each, xfail on the missing usage), and the Cursor session check
passed 2 of 3 times.

Still open: the failed session check's resumed turn ended with "RetriableError:
Connection stalled", which is Cursor's own detection of a quiet stream mid-turn,
not a connect that never answered. The same failure at the same step occurred
before the fix.

## Suggested first steps

1. ~~Require evidence for steer and pin each gate's expected steps (section 2).~~
   Done 2026-10-23.
2. ~~Add a live command-policy step and a gateway-denial check (section 3).~~
   Command-policy step done 2026-10-25 (verified on every shell gate);
   gateway-denial check done 2026-10-26.

These were the cheapest changes that find the most. Next, by the same measure:

3. ~~Fix CI (section 4).~~ Dropped 2026-10-26: the live workflow was removed,
   and `latest_verified` was brought up to date.
4. ~~Require evidence for effort, per-turn model and MCP (section 2).~~ Done
   2026-10-26, not yet run live: a receipt from the fake MCP server, and the
   provider's own record of model and effort where the sandbox has one.
