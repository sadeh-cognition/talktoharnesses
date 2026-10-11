# Live harness testing: sandbox and infrastructure gates

Snapshot date: 2026-10-11

This source snapshots `docs/live-testing.md` after the provider gates moved
into TTH-managed Docker sandboxes and gained MCP, structured-question,
denied-approval, per-turn model, effort and RTK steps, and after the
credential-free infrastructure gates were added. It supersedes the flags and
selectors of the earlier live-testing source, which describe the gates before
the split services, without rewriting it.

---

Opt-in live gates prove create, resume, and advertised-capability support
against the packaged compatibility floor through the official HTTP client and
an in-process Django ASGI proxy worker. They use disposable workspaces, may
incur provider cost, and must never run against an untrusted repository change
with production credentials.

The proxy worker always uses `RemoteHarnessAdapter` and spawns each kind's
Docker sandbox on demand — no split configuration is needed beyond Docker and
the kind's credential file. When a live flag is enabled, missing credentials,
SDKs, executables, a CLI below the floor, or missing advertised capabilities
are **failures**, not skips.

The manual GitHub workflow (`.github/workflows/live.yml`) targets
provider-specific self-hosted runner labels: `self-hosted`,
`talktoharnesses-live`, and the provider name. Each runner needs Docker and the
provider's credential file in the runner user's `HOME`. The job pre-builds the
kind's image with `deploy/build-splits.sh` so the pytest run does not spend its
timeout on the build. It does not install native harnesses or synthesize
credential files. Its `infra` job runs the credential-free infrastructure gates
(see below) on a GitHub-hosted `ubuntu-latest` runner, which only needs Docker.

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

The fixture boots an isolated container from the `tth-<kind>:latest` image,
seeds the kind's host credential file (override the source with
`TTH_SANDBOX_<KIND>_AUTH_FILE`), strips the kind's API-key env var so seeded
host-file authentication is what's proven, and removes the container and its
volumes afterward. A missing image is built on demand; pre-build with
`deploy/build-splits.sh` to keep the gate fast. See
`deploy/README.md` for the per-kind credential file
table.

### Infrastructure gates

These gates need Docker but no provider login. The split ones boot a kind's
split with its echo adapter (`TTH_SPLIT_ADAPTER_FACTORY`, forwarded into the
container); a prompt carrying `[echo-delay=N]` keeps an echo turn in flight for
N seconds.

| Gate | Flag | Prerequisites | Proves |
| --- | --- | --- | --- |
| `tests/live/test_sandbox_docker.py` | `TALKTOHARNESSES_SANDBOX_DOCKER=1` | `tth-codex` image, network | gateway boot and reuse, alias repair, egress allow/deny, `--noproxy` and `git push` blocked, no API key in the container |
| `tests/live/test_custom_sandbox_image_live.py` | `TALKTOHARNESSES_SANDBOX_DOCKER=1` | `tth-codex` image | a policy-derived image follows its base and superseded images are removed |
| `tests/live/test_sandbox_workspace_live.py` | `TALKTOHARNESSES_SANDBOX_WORKSPACE=1` (`TALKTOHARNESSES_SANDBOX_WORKSPACE_KIND`, default `claude`) | the kind's image, network | repo-declared workspace setup provisions, skips, fails with its exit status, and is a no-op without a setup file |
| `tests/live/test_split_claude_sandbox_echo.py`, `tests/live/test_split_opencode_sandbox_echo.py` | `TALKTOHARNESSES_SPLIT_INTEGRATION=1` | none (images build on demand) | the proxy journey through a sandboxed split, on-demand provisioning including the local image build, and process adoption |
| `tests/live/external/test_proxy_restart_reattach.py` | `TALKTOHARNESSES_PROXY_RESTART=1` | none (rebuilds `tth-claude`) | a proxy SIGKILLed mid-turn reattaches to the split session on restart and finishes the turn from the committed cursor; a turn whose split lost its session settles as `turn_lost_on_restart` and the next turn resumes natively |
| `tests/live/external/test_proxy_container_smoke.py` | `TALKTOHARNESSES_PROXY_CONTAINER=1` | a local Docker socket; `TALKTOHARNESSES_PROXY_IMAGE` or a build of the proxy image | the proxy image's token setup, host-path translation for the sandboxes it creates, reaching gateways over `TTH_GATEWAY_NETWORK`, and recovering an in-flight turn after a crash restarts it under the same worker id |
| `tests/live/test_policy_provider_sessions.py` | `TALKTOHARNESSES_POLICY_PROVIDERS=1` | every kind's host login | a start and a resume per kind with credentials proxied through the gateway, API keys removed |

The two `tests/live/external` gates run the proxy out of process
(`tests/live/external_proxy.py`): as a child process on the production `host`
settings, or as the proxy image. Neither uses the test database.

Run each gate as an isolated pytest invocation of that file. Do not mix live
files into a `pytest tests/` unit session: `tests/live/conftest.py` switches the
session Django database to file-backed SQLite so the in-process worker and ASGI
requests share one connection.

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
Every gate calls `run_live_gate` in `tests/live/helpers.py`, and states what its
kind supports:

| Argument | Meaning |
| --- | --- |
| `question_tool` | the kind's native question tool (`AskUserQuestion`, `request_user_input`, `question`, ...), or None |
| `rtk` | `"hook"` where an RTK hook or plugin rewrites commands, `"rules"` where only RTK's rules file is seeded, or None |
| `mcp` | attach the fake MCP server; must equal the probed `supports_mcp_servers` |
| `override_model` | the per-turn model to switch to; by default one the probe advertises |

1. Create a harness and probe it. Assert `supports_resume`. The probed identity
   must meet the packaged floor; it need not match a specific patch. Print the
   probed version and `version_advisory` status.
2. Create a conversation and submit a unique deterministic prompt.
3. Consume canonical SSE `ConversationEvent`s through the authoritative
   terminal event. Answer `interaction_requested` events with
   `resolve_interaction`.
4. For the successful create and resume turns, observe `usage_updated` before
   the terminal event. Every reported token value must be a nonnegative integer,
   and at least one reported value must be positive. Providers may omit token
   categories they do not report.
5. RTK: with a hook, `git status` must show up as `rtk git status` in the
   sandbox's `rtk gain --history`. With rules only, the rules file must hold
   RTK's rules, and a turn asked to check the git status (the gate makes the
   workspace a repository first) must have run it through `rtk`: rtk's history
   shows it, or the requested command names it. Codex runs unapproved commands
   in its own sandbox with `$HOME` read-only, so rtk cannot record them there.
6. Close the proxy-managed runtime (native session id is retained), submit a
   second unique prompt, observe `session_resumed` with that same id, and
   assert the first turn is not replayed.
7. On the resumed conversation:
   - **MCP servers** — the harness is configured with a loopback fake MCP
     server (`tests/live/fake_mcp.py`) that refuses requests without its
     bearer header. A turn must call its tool with a fresh token, the fake must
     record it (so the proxy's relay restored the header the sandbox gateway
     stripped), and a tool event must name the tool.
   - **Structured questions** — a turn asks for one question with two options
     through `question_tool`; it must surface as a `structured_question`, and
     the first option, which the gate answers, must reach the model.
   - **Denied approval** (shell kinds, not yolo) — the gate denies the turn's
     approvals: the turn must settle cleanly (Claude Code and Codex complete
     it; Grok ends it with stop reason `cancelled`, reported as
     `turn_interrupted`), the command's file must not exist, and no tool for the
     command may complete successfully.
   - **Per-turn model** — a baseline turn, a turn with `override_model`, and a
     turn without one. Where the provider reports which model wrote a message
     (`assistant_message_completed.model`), the override must change it and the
     next turn must restore it; otherwise all three turns must complete.
8. Exercise broker-compatible approval/question handling when the live stream
   surfaces interactions for advertised capabilities.
9. For each advertised capability, run the matching feature gate on the resumed
   conversation:
   - **multi-interaction** — one turn that defers at least two interactions
   - **nested activity** — observe `activity_started` (unpublished until a
     normalizer emits it)
   - **steer** — steer an in-flight turn and reach `turn_completed`
   - **interrupt** — interrupt an in-flight turn and reach `turn_interrupted`
10. Effort: when the probe advertises efforts for the configured model, a
    second harness with another effort (preferring `low`) and the same sandbox
    policy must start a session reporting that effort and complete a turn with
    usage.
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
