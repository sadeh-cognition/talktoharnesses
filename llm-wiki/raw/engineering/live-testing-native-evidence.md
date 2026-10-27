# Live harness testing: native evidence and the CI infrastructure job

Snapshot date: 2026-10-26

This source snapshots `docs/live-testing.md` after the per-turn model, effort
and MCP steps gained evidence beyond TTH's own events. Codex, Grok, Muse Code
and Prime Agent gates read each turn's model from the provider's session
files in the running sandbox (`model_evidence="native"`), and Codex, Grok and
Prime Agent gates the effort the provider applied (`effort_evidence="native"`);
the fake MCP server returns a fresh receipt code the reply must repeat. The
credential-free infrastructure gates run in CI's `live-infra` job
(`.github/workflows/ci.yml`). It supersedes
[Live testing: gates run locally](live-testing-local-only.md) without
rewriting it.

---

Opt-in live gates prove create, resume, and advertised-capability support
against the packaged compatibility floor through the official HTTP client and
the proxy image, which every gate runs as a container the way it ships
(`tests/live/external_proxy.py`). They use disposable workspaces, may incur
provider cost, and must never run against an untrusted repository change with
production credentials.

Each test gets its own proxy container under a temporary root: its own
network, loopback port, SQLite database, sandbox state and workspace, which is
the only mount root. The image is built from the working tree once per session
(`docker buildx bake proxy`, tag `tth-proxy:live-test`; set
`TALKTOHARNESSES_PROXY_IMAGE` to use another). The proxy spawns each kind's
Docker sandbox on demand — no split configuration is needed beyond Docker and
the kind's credential file. A failed test prints the tail of the proxy's log,
and the whole log stays in the test's temporary directory
(`live-proxy*/data/log/backend.log`). When a live flag is enabled, missing credentials,
SDKs, executables, a CLI below the floor, or missing advertised capabilities
are **failures**, not skips.

The provider gates run locally, on a machine with Docker and the providers'
logins; no CI workflow runs them. The [infrastructure gates](#infrastructure-gates),
which need only Docker, run in CI's `live-infra` job (`.github/workflows/ci.yml`)
on every push and pull request.

## Flags and selectors

Every provider's live gate runs the full journey through a TTH-managed Docker
container. Enable it with `TALKTOHARNESSES_LIVE_<KIND>_SANDBOX=1` and run
`tests/live/test_<kind>_sandbox_live.py`:

| Provider | Flag | Pytest selector |
| --- | --- | --- |
| Grok | `TALKTOHARNESSES_LIVE_GROK_SANDBOX=1` | `tests/live/test_grok_sandbox_live.py` |
| Cursor | `TALKTOHARNESSES_LIVE_CURSOR_SANDBOX=1` | `tests/live/test_cursor_sandbox_live.py` |
| Codex | `TALKTOHARNESSES_LIVE_CODEX_SANDBOX=1` | `tests/live/test_codex_sandbox_live.py` |
| Claude Code | `TALKTOHARNESSES_LIVE_CLAUDE_SANDBOX=1` | `tests/live/test_claude_sandbox_live.py` |
| OpenCode | `TALKTOHARNESSES_LIVE_OPENCODE_SANDBOX=1` | `tests/live/test_opencode_sandbox_live.py` |
| Prime Agent | `TALKTOHARNESSES_LIVE_PRIME_AGENT_SANDBOX=1` | `tests/live/test_prime_agent_sandbox_live.py` |
| Muse Code | `TALKTOHARNESSES_LIVE_MUSE_SANDBOX=1` | `tests/live/test_muse_sandbox_live.py` |

Each gate's `proxy_environment` fixture mounts the directory of the kind's
host login into the proxy container at its own path (override the file with
`TTH_SANDBOX_<KIND>_AUTH_FILE`). The container gets no API key, so the seeded
login is what the gate proves. The sandbox comes from the `tth-<kind>:latest`
image, and the proxy, its sandboxes and their volumes are removed afterward. A missing image is built on demand; pre-build with
`deploy/build-splits.sh` to keep the gate fast. See
[`deploy/README.md`](../deploy/README.md) for the per-kind credential file
table.

The OpenCode gate runs `TALKTOHARNESSES_OPENCODE_MODEL` (default
`opencode/big-pickle`, free). Free models are rate-limited per key, and a 429
mid-run stalls the gate's turns (each retry shows as a `provider_retry`
warning). With an OpenCode Console balance, `opencode/deepseek-v4.1-flash` or
`opencode/glm-5.3-flash` avoids that (about $0.15 a run); each is the other's
per-turn model override and both advertise effort.
`tests/live/test_policy_provider_sessions.py` reads the same
`TALKTOHARNESSES_<KIND>_MODEL` variables; without one, Cursor runs the gate's
`composer-2.5[fast=false]`, since Cursor's `default` model asks a plain login
for a payment method, and every other kind runs its provider's default.

### Infrastructure gates

These gates need Docker but no provider login. The split ones boot a kind's
split with its echo adapter (`TTH_SPLIT_ADAPTER_FACTORY`, forwarded into the
container; `TTH_SPLIT_ADAPTER_FACTORY_<KIND>` overrides it for one kind, so two
kinds' echo splits can run side by side); a prompt carrying `[echo-delay=N]` keeps an echo turn in flight for
N seconds.

| Gate | Flag | Prerequisites | Proves |
| --- | --- | --- | --- |
| `tests/live/test_sandbox_docker.py` | `TALKTOHARNESSES_SANDBOX_DOCKER=1` | `tth-codex` image, network | gateway boot and reuse, alias repair, egress allow/deny, `--noproxy` and `git push` blocked, no API key in the container; a policy local service on the host loopback reached by name, other host ports not |
| `tests/live/test_custom_sandbox_image_live.py` | `TALKTOHARNESSES_SANDBOX_DOCKER=1` | `tth-codex` image | a policy-derived image follows its base and superseded images are removed |
| `tests/live/test_sandbox_workspace_live.py` | `TALKTOHARNESSES_SANDBOX_WORKSPACE=1` (`TALKTOHARNESSES_SANDBOX_WORKSPACE_KIND`, default `claude`) | the kind's image, network | repo-declared workspace setup provisions, skips, fails with its exit status, and is a no-op without a setup file |
| `tests/live/test_split_claude_sandbox_echo.py`, `tests/live/test_split_opencode_sandbox_echo.py` | `TALKTOHARNESSES_SPLIT_INTEGRATION=1` | none (images build on demand) | the proxy journey through a sandboxed split, on-demand provisioning including the local image build, and process adoption |
| `tests/live/test_split_switch_sandbox_echo.py` | `TALKTOHARNESSES_SPLIT_INTEGRATION=1` | none (images build on demand) | a conversation switched from the Claude Code split to OpenCode's keeps its id and sequence across sandbox scopes and images |
| `tests/live/external/test_proxy_restart_reattach.py` | `TALKTOHARNESSES_PROXY_RESTART=1` | none (rebuilds `tth-claude`) | a proxy container SIGKILLed mid-turn and replaced by a new one reattaches to the split session and finishes the turn from the committed cursor; a turn whose split lost its session settles as `turn_lost_on_restart` and the next turn resumes natively |
| `tests/live/external/test_proxy_container_smoke.py` | `TALKTOHARNESSES_PROXY_CONTAINER=1` | a local Docker socket; `TALKTOHARNESSES_PROXY_IMAGE` or a build of the proxy image | the proxy image's token setup, host-path translation for the sandboxes it creates, reaching gateways over `TTH_GATEWAY_NETWORK`, and recovering an in-flight turn after a crash restarts it under the same worker id |
| `tests/live/test_policy_provider_sessions.py` | `TALKTOHARNESSES_POLICY_PROVIDERS=1` | every kind's host login | a start and a resume per kind with credentials proxied through the gateway, API keys removed |

The two `tests/live/external` gates crash the proxy container: the restart
gate replaces it with a new container (a new worker id, which must wait out the
dead one's lease), the smoke gate restarts the same one (the same worker id).
The gates that inspect the proxy read its SQLite database from the host.

Run each gate as an isolated pytest invocation of that file, and never mix live
files into a `pytest tests/` unit session.

Example:

```bash
uv sync --locked --extra django --extra client
deploy/build-splits.sh latest cursor   # optional pre-build
TALKTOHARNESSES_LIVE_CURSOR_SANDBOX=1 \
uv run pytest tests/live/test_cursor_sandbox_live.py -q
```

A conventional executable override such as `TALKTOHARNESSES_CURSOR_EXECUTABLE`
belongs in the split image's environment, not the proxy test process.

## What each gate proves

Each gate drives `AsyncTalkToHarnessesClient` against the production worker
composition (Django persistence, remote adapter registry, runtime manager) over
ASGI. Provider adapters and harness processes live in the configured split.
Every gate calls `run_live_gate` in `tests/live/gate.py`, and states what its
kind supports:

| Argument | Meaning |
| --- | --- |
| `question_tool` | the kind's native question tool (`AskUserQuestion`, `request_user_input`, `question`, ...), or None |
| `rtk` | `"hook"` where an RTK hook or plugin rewrites commands, `"rules"` where only RTK's rules file is seeded, or None |
| `features` | the capabilities the probe must advertise, exactly: `steer`, `interrupt`, `multi_interaction`, `nested_activity`, `mcp`, `effort`, `modes` |
| `model_evidence` | `"message"` where the provider reports the model per message (Claude Code, OpenCode), `"native"` where it records each turn's model in its session files (Codex, Grok, Muse Code, Prime Agent; read by `tests/live/native_records.py`), else None |
| `effort_evidence` | `"native"` where the provider records the effort it applied in its session files (Codex, Grok, Prime Agent), else None |
| `approvals`, `rules` | whether the kind raises approvals, and whether they carry a normalized action rules can match |
| `restricted_mode` | for kinds that advertise modes: a restrictive mode and the tool (`"shell"` or `"edit"`) it must block |
| `pinned_outcomes` | steps that cannot verify on the kind, pinned at the outcome they reach (`"unverified"` or `"skipped"`), with the reason in a comment |
| `override_model` | the per-turn model to switch to; by default one the probe advertises |
| `expected_denials` | what the scope gateways may deny during the gate: host and path glob patterns (`ExpectedDenial` in `tests/live/gateway_denials.py`), each saying why denying it is harmless |

Every step is recorded in a step report as `verified`, `unverified` (it ran
but the provider gives no evidence), `skipped` with the reason, or `failed`
with the error and the live-test line that raised it. The live conftest prints
every gate's report at the end of the run, `-q` included, so a passing run says
what it proved and a failing one names every failed step.

Each step must reach at least its pinned outcome, the way `features` pins the
capabilities: `verified` unless the gate pins it lower in `pinned_outcomes`
(the per-turn model is pinned at `unverified` where `model_evidence` is None,
and the effort where `effort_evidence` is None).
A step that falls below its pin fails, so a step that stops proving what it
did (an approval that no longer offers `cancel`, say) cannot leave the gate
green as skipped. A pin is a floor: a step that does better still passes. A
pin naming a step the gate never ran fails too.

Only a failure while creating and probing the harness stops the gate. After a
failed step the gate settles its conversation (cancels queued prompts,
interrupts the running turn, waits until it is idle), reads its event stream
on from the settled sequence, and runs the remaining steps; steps that need a
failed step's result, such as the resumes without a create session, are
reported `skipped` as not run. Settling retries transient API and connection
errors, and waits out background activity a turn left running, since a prompt
sent meanwhile only queues behind it. If the conversation does not settle, the
later steps that run turns in the gate's sandbox or read its conversation are
not run, and the settle error is raised with the failures; checks of what
earlier steps recorded still run. Two steps in a row that time out stop the
steps that run turns the same way, so a stalled provider fails the gate in
minutes instead of waiting out every step. A read that times out reopens the
event stream after the last event it read, so a timeout cuts no stream for
the steps after it. At the end the gate raises
`GateFailures`, an exception group with each failure noted with its step.

1. Create a harness and probe it. Assert `supports_resume`, and that the probe
   advertises exactly `features`: a capability change must update the gate.
2. Create a conversation and submit a unique deterministic prompt carrying a
   12-hex run token. Answer `interaction_requested` events with
   `resolve_interaction`.
3. Usage: every successful turn the gate checks must report `usage_updated`
   before its terminal event, with nonnegative values and at least one positive
   one. A turn without it is recorded, and the gate raises `MissingUsage` at
   the end when no step failed (otherwise it joins `GateFailures`). Cursor's
   gate is `xfail(strict=True, raises=MissingUsage)` because Cursor Agent omits
   usage over ACP: any other failure is still a failure, and the marker fails
   once Cursor reports usage.
4. RTK: with a hook, `git status` must show up as `rtk git status` in the
   sandbox's `rtk gain --history`. With rules only, the rules file must hold
   RTK's rules, and a turn asked to check the git status (the gate makes the
   workspace a repository first) must have run it through `rtk`: rtk's history
   shows it, or the requested command names it. Codex runs unapproved commands
   in its own sandbox with `$HOME` read-only, so rtk cannot record them there.
5. Warm resume: close the runtime, submit a second prompt, observe
   `session_resumed` with the same native id and no replay of the first turn;
   the session must then name the create turn's token.
6. Cold resume: close the runtime with `release_sandbox=true`, check the
   sandbox container is gone (its volumes stay), and ask for the token again:
   the new container must resume the same native session from the volumes.
7. On the resumed conversation:
   - **MCP servers** — a turn must call the fake MCP server's tool
     (`tests/live/fake_mcp.py`) with a fresh token through the relay; the fake
     runs on the host, which the proxy container reaches as
     `host.docker.internal`, and refuses requests without its bearer header.
     Each call returns a fresh receipt code only the server knows, and the
     reply must repeat it, so the tool's result reached the model.
   - **Structured questions** — one question with two options through
     `question_tool`; the first option, which the gate answers, must reach the
     model.
   - **Denied approval** (shell kinds, not yolo) — the command's file must not
     exist, no tool for it may succeed, and the turn must settle.
   - **Command policy** (shell kinds with a command guard) — every gate's
     sandbox policy carries a project command rule denying `touch`, and the
     model is asked to `touch` a fresh file. The file must not exist and no
     tool for it may succeed. Where the guard runs before execution (Claude
     Code, and Grok through a `PreToolUse` hook its image enforces), no
     approval may be raised for the command. Where it acts on
     approvals, the gate holds the command's approval so no answer can race
     the guard, which must deny it automatically, with an audit that names no
     rule. The gate denies any other approval naming the file, a model working
     around `touch` (`python3 -c ...`, say), so the gate neither runs the
     workaround nor holds an approval the rule never decides. A model that
     calls no tool for the command, or tries only workarounds, leaves the
     step `unverified`: where the guard runs before execution, the step is
     verified only by a blocked tool call whose `command` the rule denies. Skipped in yolo mode (except on Claude Code and Grok, whose
     guards run there too) and in gates that run no shell commands (Prime
     Agent, Muse Code).
   - **`allow_session`**, in a conversation of its own — the second run of the
     same command must not ask, and a new conversation in the same scope must
     ask again. Skipped where the approval does not offer it.
   - **`cancel`** — the command must not run and the turn must end
     `turn_interrupted`. Skipped where the approval does not offer it.
   - **Rules** — an approval answered with a conversation-scoped allow rule,
     then with a deny rule (created through the rules endpoint): the second run
     of each command must be resolved automatically, and its audit must name the
     rule. Only the approval naming the step's command gets the rule; any
     other approval in those turns (the model calling the MCP tool again, say)
     is allowed once and plays no part in the step. A kind whose approvals
     carry no normalized action states `rules=False`, and its approvals must
     then carry none.
   - **Per-turn model** — a baseline turn, a turn with `override_model`, and a
     turn without one. With `model_evidence="message"` the reported model must
     change and be restored. With `"native"` the provider's session files,
     read from the running sandbox, must record the three turns on the
     baseline, the override and the baseline again; the override avoids the
     recorded baseline, since providers do not always list their default
     first. Otherwise the step is `unverified`.
   - **multi-interaction**, **nested activity**, **interrupt** — where
     advertised.
   - **Steer** (where advertised) — once the provider streams output for a
     busy turn (reasoning, text, or a started tool), the gate steers it with
     a prompt asking for a fresh token. The busy turn ends on its own, so the
     turn completing proves nothing: the turn must record `turn_steering`, no
     new turn may be queued (a steer the adapter refuses is queued instead),
     and the turn's reply must carry the token.
   - **Queue** (kinds without steer, where a prompt sent mid-turn queues) — a
     prompt queued behind a running turn is cancelled, another is queued and
     edited; it must start only after the running turn ends, with the edited
     text, and no turn's output may land on another.
   - **Transcript import** — the conversation's export imported into a new
     conversation, which must name the token after the handoff seed.
   - **Switch** — to a second harness of the kind; after the handoff seed the
     new session must name the token.
8. Restricted mode: a harness in `restricted_mode` must block a write without
   asking for it (approvals are denied, and none may name the file).
9. Effort: a second harness with another advertised effort (preferring `low`)
   must start a session reporting it and complete a turn. With
   `effort_evidence="native"` the provider's session files must record only
   that effort; otherwise the step is `unverified`, since TTH's own events
   only show it asked.
10. Gateway denials: every request or connection the scope gateways denied
    during the gate must match `expected_denials`. Every live proxy runs with
    `TTH_GATEWAY_LOG_DENIED_PATHS=1`, so each gateway records every denial,
    with its method and path (never the query), in `denials.jsonl` in its
    scope's state directory before the 403 leaves; the file outlives the
    container a cold resume removes. `GatewayDenials` in
    `tests/live/gateway_denials.py` reads every scope's file. An unexpected
    denial fails the step with the endpoint named: admit the route in
    `src/talktoharnesses/gateway/routes.py` if the CLI needs it, or add it to
    the gate's list with the reason denying it is harmless. A failed live test
    also lists every denial in its report, so a provider error that hides a
    denied endpoint (Cursor's "Connection stalled", OpenCode's `Forbidden`)
    names it. A gateway image without the `denied-paths` feature fails the
    sandbox's preparation (`gateway_outdated`) rather than recording nothing.
11. Shut the worker down so no owned task, client, responder, process, or
    descendant remains.

Live tests may print probed versions, advisory status, and pass/fail state. They
must not print prompts, credentials, environment values, native payloads, or
executable paths beyond the configured path already known to the operator.

## After a live gate

A passing live gate on a platform already covered by the floor does **not**
require a JSON edit for the CLI to be accepted at runtime. Optionally bump
`latest_verified` in that harness's packaged compatibility document and
regenerate `SUPPORTED_HARNESSES.md` with
`uv run python scripts/render_supported.py` so the advisory tracks the last
live proof.

Raise the floor only when the adapter can no longer drive older identities.
Add a platform to `floor.platforms` only after a live gate passes on that
platform. Adapter-owned capability flags change only when the adapter itself
gains or loses an operation.
