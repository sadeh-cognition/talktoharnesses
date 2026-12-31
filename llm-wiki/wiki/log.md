---
type: log
title: Wiki Log
status: maintained
audiences:
  - product
  - developer
tags:
  - type/log
last_verified: 2026-08-30
verified_against_commit: 78003994d9fe93108ce5a6bc3591ab2e2ef904d9
---

# Wiki Log

Entries are appended using `## [YYYY-MM-DD] operation | Title`.

## [2026-12-28] repair | Clarify when a local login blocks sandbox preparation

- Updated [Sign in to Providers](requirements/sign-in-to-providers.md) and
  [Project Sandbox Policies](requirements/project-sandbox-policies.md) with
  pre-build admission, API key takeover, and the rule for optional kinds with
  a resolved login file.

## [2026-12-12] repair | Emit per-turn Claude usage and cost deltas across turns and resume

- Claude Code's `modelUsage` and `total_cost_usd` are session-cumulative across
  turns and `--resume`. `tth_types.usage.SessionUsageBaseline` now tracks the
  session baseline and computes per-turn deltas (with counter-reset protection),
  while the proxy folds per-turn and handoff-seed usage/cost into
  `binding.session_usage` and forwards it on resume with stale-split fallback.
- Updated [Report Harness Token Usage](requirements/report-harness-token-usage.md)
  (current behavior, implementation evidence, test evidence) against baseline
  `d649ddde` plus this working tree. Acceptance criteria are unchanged.

## [2026-10-18] repair | Fix code review findings in the containerized proxy and grants

- Run directories beside the project are admitted only under a policy that
  sets `run_directories` (off by default), not by name alone. Cursor session
  grants key on the input the tool call reported, and a call with no known
  input grants nothing. The MCP relay in the proxy container sends loopback
  servers to `host.docker.internal`; admission compares the daemon's view of
  the proxy's state with each mount.
- `deploy/run-proxy.sh` recreates the container when any run setting changed,
  checks everything before stopping the running one, mounts the socket
  `DOCKER_HOST` or the Docker context names, reads and mounts the env file,
  refuses a data directory inside a mount root, and takes over the host
  proxy's database and scope containers on its first start. The proxy image
  copies only what it runs and builds.
- The live gates find a conversation's sandbox through the proxy database and
  the reaper's notion of last use, mount the configured socket, bypass host
  HTTP proxies for loopback, count busy-turn timeouts as stalls, read the log
  once, and prove the policy gate's resume through its events.
- Updated [Project sandbox policies](requirements/project-sandbox-policies.md),
  [Resolve approvals and structured questions](requirements/resolve-approvals-and-structured-questions.md)
  and [Deployment](operations/deployment.md) against baseline `c332a20` plus
  this working tree.

## [2026-10-15] maintain | Admit run directories beside the project as workspaces

- Policy scopes now mount a Git-free directory beside the project root, named
  after it, as a writable workspace, so Agentbahn runs in isolated directories
  can start harness sessions.
- Updated [Project sandbox policies](requirements/project-sandbox-policies.md)
  (current behavior, test evidence).

## [2026-09-30] maintain | Typecheck Python with Pyrefly

- Python typechecking now uses Pyrefly's `strict` preset instead of strict
  Pyright in the root project and every `tth-<kind>` split. The CI static
  gate and `make lint` in the root and every split run `uv run pyrefly check`;
  `missing-override-decorator` and `open-unpacking`, which strict Pyright did
  not check, stay disabled.
- Updated [Development Guidelines](operations/development-guidelines.md)
  against baseline `73482d6` plus this working tree.

## [2026-09-28] repair | Render policy image instructions canonically and scope image cleanup

- Code reviews found texts the image instruction scanner and BuildKit read
  differently, false rejections, and image cleanup that reached other state
  roots. The scanner is replaced by `tth_types.image_instructions`, whose
  instructions the proxy renders again in a canonical form; derived images are
  tagged and collected per state root, built before the scope lock by the
  daemon's own builder, and rebuilt when the base changes during a build; the
  environment check covers every variable the split service reads; a policy
  without instructions serializes without the field.
- Updated [Customize sandbox images](requirements/customize-sandbox-images.md)
  (current behavior, gap, evidence),
  [Reclaim sandbox scopes](requirements/reclaim-sandbox-scopes.md),
  [Project sandbox policies](requirements/project-sandbox-policies.md) and
  [Sandbox Toolchain Hygiene](decisions/sandbox-toolchain-hygiene.md), against
  baseline `e908d9f` plus this working tree. Acceptance criteria are
  unchanged.

## [2026-09-28] repair | Stop harness image builds reading a shared cache mount

- A code review showed that texts parsed differently by the instruction scanner
  and BuildKit let a policy build run `RUN --mount=type=cache` on the
  `/root/.cache/uv` cache the split images' `uv sync` steps read. The split
  template now builds the service venv with `UV_NO_CACHE=1` and no cache mount.
- Updated [Customize sandbox images](requirements/customize-sandbox-images.md)
  (current behavior, gap, evidence) and
  [Sandbox Toolchain Hygiene](decisions/sandbox-toolchain-hygiene.md)
  (decision, rebuild cost), against baseline `e908d9f` plus this working tree.
  The scanner divergences themselves remain open.

## [2026-09-28] ingest | Customize sandbox images

- Added the approved source
  [sandbox image customization amendment](../raw/product/sandbox-image-customization-amendment.md):
  Dockerfile instructions in a project's sandbox policy are the only way to
  customize sandbox images, `.tth/setup.sh` covers workspace dependencies
  only, derived images follow their harness image, and unused images are
  removed automatically.
- Added [Customize sandbox images](requirements/customize-sandbox-images.md)
  against baseline `e908d9f` plus this working tree, and linked it from the
  index and [Requirements by Status](maps/requirements-by-status.md).
- Updated [Sandbox Toolchain Hygiene](decisions/sandbox-toolchain-hygiene.md),
  [Provision Sandbox Workspaces](requirements/provision-sandbox-workspaces.md),
  [Project sandbox policies](requirements/project-sandbox-policies.md),
  [Reclaim sandbox scopes](requirements/reclaim-sandbox-scopes.md),
  [Deployment](operations/deployment.md) and
  [Isolated Harness Runtimes](capabilities/isolated-harness-runtimes.md).

## [2026-09-28] ingest | Add the split session reattach decision page

- Added [Split Session Reattach Decision](decisions/split-session-reattach.md)
  from `raw/engineering/adr-0008-split-session-reattach.md`, so ADR 0008 has a
  decision page like ADRs 0001 to 0007, with code and test evidence verified
  against `247a3b0`.
- Linked it from the index, the [Developer overview](maps/developer-overview.md),
  and the Related sections of
  [Runtime Isolation Architecture](architecture/runtime-isolation.md) and
  [Split Services Architecture](decisions/split-services.md).

## [2026-09-28] repair | Check the recreated gateway's alias in the live Docker gate

Review follow-up to the reattachment fix, against baseline `ef27349`.
`tests/live/test_sandbox_docker.py` now asserts the `tth-gateway.invalid`
alias on the recreated gateway as well as the reattached one, and reads a
null alias list as empty so a missing alias fails the assertion instead of
raising `TypeError`. After the initial health checks it keeps only the split
token, since each gateway recreation publishes a new host port. One helper
runs the three preparation retries. The test passes with a gateway image built
from `ef27349`. Clarified the gap sentence in
[Project sandbox policies](requirements/project-sandbox-policies.md), which
now records `ef27349` as its verified commit, and noted that baseline on the
live evidence in [Reclaim sandbox scopes](requirements/reclaim-sandbox-scopes.md).

## [2026-09-28] repair | Reuse upstream connections on gateway keep-alive tunnels

- `npm ci` in a repository's `.tth/setup.sh` stalled behind the policy gateway
  after 75 tarballs and ran past the 900 s setup timeout. The gateway's
  `server_connect` rewrote each upstream address to a pinned IP. mitmproxy
  reuses a connection only while its address equals the next request's host
  and port, so every request opened another upstream connection and left it
  open. mitmproxy allows five open connections per address for each client
  connection, so the sixth request on a tunnel waited for the registry to
  close an idle one. npm's 15 pooled sockets therefore stalled together.
- The gateway now runs on `GatewayEventLoop`, whose `getaddrinfo` refuses a
  name when any answer is not a public address. mitmproxy connects only to
  those answers, so pinning holds without rewriting the address.
  `server_connect` keeps the host name and still sets it as the SNI.
- Denial log lines now include the host, never the path, query, body or headers.
  `server_connect` refusals and refused DNS answers (`private_address`) are
  logged too, and a disallowed port on an allowed host is `port_denied`.
- The gateway fails closed off `GatewayEventLoop`: `server_connect` refuses
  every upstream host on another loop and any non-TCP transport. Passive
  lookups for its own listening sockets skip the check. `GatewayConfig`
  requires the split address to be an IP literal, since only literals skip
  resolution.
- Updated [Project sandbox policies](requirements/project-sandbox-policies.md)
  and the deployment guide. A domain-fronting denial logs the tunnel's host,
  never the Host value the agent sent.

## [2026-09-28] repair | Detach a running gateway in the live Docker gate

Against baseline `247a3b0`, `tests/live/test_sandbox_docker.py` failed at
`gateway.reload()` with Docker `NotFound`, whatever the gateway image. It stopped
the gateway before detaching it from the scope network. Since `37c8daf`,
preparation recreates a stopped gateway instead of restarting it, so that
container no longer existed. The test now detaches a running gateway, so
preparation must reattach that container with its `tth-gateway.invalid` alias.
A separate step stops the gateway and asserts that it is recreated. The
credential directory replacement and egress checks are unchanged. Updated the
test evidence and gap in
[Project sandbox policies](requirements/project-sandbox-policies.md) and the
test evidence in [Reclaim sandbox scopes](requirements/reclaim-sandbox-scopes.md).

## [2026-09-28] ingest | Snapshot ADR 0008 into the vault

- Preserved `docs/adr/0008-split-session-reattach.md` verbatim as
  `raw/engineering/adr-0008-split-session-reattach.md`, like ADRs 0001 to 0007.
- [Runtime Isolation Architecture](architecture/runtime-isolation.md) and
  [Split Services Architecture](decisions/split-services.md) linked the
  repository file directly, which failed `wiki_lint` with `link-outside-vault`.
  Both now link the snapshot, and the decision page lists it as a source.

## [2026-09-28] fix | Deny domain fronting through admitted gateway tunnels

- Inside a CONNECT tunnel mitmproxy takes `request.host` from the tunnel and
  forwards the agent's Host header, absolute-form target and HTTP/2
  `:authority` unchanged. The policy gateway admitted requests by
  `request.host` alone and pinned SNI to it. A request tunnelled to an allowed
  host could therefore name another tenant of the same CDN, such as Fastly for
  PyPI or Cloudflare for npm, if the CDN routes by Host. A matching provider
  route would also have received real credentials. Unit tests and a manual
  mitmproxy 12.2.3 probe confirmed all three request shapes were admitted.
- `requestheaders` now denies with `egress_denied` unless every Host header and
  any request-target authority names the admitted host. Only ASCII case, a
  trailing dot and `:443` may differ (`same_host` in
  `src/talktoharnesses/gateway/routes.py`). The check runs after the gateway's
  own routes, which set their own Host header. Denial logs are unchanged and
  still carry no path, query or header.
- Updated [Project sandbox policies](requirements/project-sandbox-policies.md).
  Inspected baseline: `247a3b0` plus the uncommitted gateway change.

## [2026-09-27] implement | Reattach to split sessions that outlive a proxy restart

- A dropped proxy event stream detaches the split session instead of closing
  it; frames get ids when queued and sent frames are retained, and
  `GET /v1/sessions/{sid}/events?after=<id>` replays them. Detached sessions
  close after `TTH_SPLIT_DETACH_GRACE_SECONDS` (default 120).
- The proxy commits `ConversationState.split_stream` (binding, split session,
  last frame) with every event batch. Recovery classifies a turn in flight as
  `reattach` when that cursor matches the binding and continues it on the
  surviving split session (reason `session_reattached`). A turn that cannot be
  reattached is settled at once as `outcome_unknown` with reason
  `turn_lost_on_restart` rather than native-resumed. See ADR 0008.
- The proxy's reattach opens the replay stream itself, so the split's cursor
  check is the only one; there is no separate session status route. The
  split session lifecycle tests are one vendored module,
  `tests/test_split_sessions.py`, checked by `scripts/check_split_drift.py`.
- The split's session store decides what a departing subscriber means: a
  session whose end frame was sent closes, any other detaches with a retained
  expiry task. A failed reattach still closes its split session, and recovery
  then clears the dead cursor and classifies again.

## [2026-09-26] implement | Stop sandbox scopes on runtime close and keep recovery leases alive

- `POST /conversations/{id}/runtime/close?release_sandbox=true` also stops the
  conversation's sandbox scope after the close: the containers and network go
  and the volumes stay, unless another runtime in this process uses the scope.
  The scope comes from the conversation's binding, so the stop also works
  after the idle reap closed the runtime. The Python client exposes it as
  `close_runtime(..., release_sandbox=True)`. Updated
  [Reclaim sandbox scopes](requirements/reclaim-sandbox-scopes.md).
- Sandbox preparation classifies Docker failures in one place. Exhausted
  network address pools become `sandbox_unavailable` with reason
  `network_pool_exhausted`. The policy gateway image build shares the split
  image build runner, so a failed build logs its output and reports
  `image_build_failed`.
- The runtime manager reports unexpected start failures as
  `runtime_start_failed`; other unclassified failures keep `invalid_state`.
  Harness switch failures now log their cause.
- The worker heartbeat only renews leases, and takeover recovery runs in its
  own task, so a recovery longer than a lease no longer lets the leases it
  claimed expire. Takeover recovery starts only after startup recovery, and a
  drain stops any recovery between batches. Recovery asks a conversation's harness whether it supports
  resume, which prepares its sandbox, only when the conversation has live
  work and a native session to resume.

## [2026-09-21] fix | Keep authentication state local to each request

- Replaced separate HTTP and SSE retry loops with one HTTPX authentication flow.
  SSE reconnections get fresh authentication retry state after transport failure.
- Documented the final-token rejection callback and its HTTP/SSE regression
  coverage, so credential stores handle rejection before caller error translation.

## [2026-09-20] implement | Resolve shared client credentials per request

- Added async token providers to the official HTTP client. A changed token
  permits one retry after a 401; HTTP bodies, idempotency keys, and SSE cursors
  survive that retry. Provider clients leave rotation and revocation to the
  credential store.
- Recorded real HTTP test evidence and updated the client interface and docs.

## [2026-09-18] operation | Harden workspace setup lifecycle

- Review follow-ups on workspace provisioning: setup moved out of the
  manager into `runtime/workspace_setup.py`, whose `prepare_workspace` now
  serves client starts, recovery resumes and candidate runtimes (recovery
  previously skipped setup, so an image or manifest change went unchecked).
- `WorkspaceSetupRecorder` owns the setup event commits and writes no
  process row, so a late `on_started` from the uncancellable docker exec
  thread can no longer revive a failed process; conflicts are retried instead
  of escaping as a retryable `optimistic_conflict`.
  `SandboxManager.prepare_workspace` also stops delivering the callback once
  it has returned. The sandbox raises a typed `WorkspaceSetupFailed`
  (`reason`, `exit_code`, `output_tail`) instead of a details dict the
  runtime had to pick apart.
- Runner: SIGKILL is sent to the whole process group after the grace period
  independent of the shell's fate; the `fcntl` import is deferred so the
  proxy package imports on Windows.
- Proxy: setup output is kept as a rolling 4 KiB tail and logged line by line
  while streaming instead of accumulating in memory.
- Updated [Provision sandbox workspaces](requirements/provision-sandbox-workspaces.md)
  (behavior, gap, acceptance criteria).

## [2026-09-18] ingest | Sandbox workspace provisioning

- Added the approved product source `raw/product/sandbox-workspace-provisioning.md`
  (approved 2026-09-18): TTH owns project-environment setup inside sandboxes
  through a repo-declared `.tth/setup.sh`, toolchains download on demand into
  `/data`, and the split service's runtime is invisible to agents.
- New requirement [Provision sandbox workspaces](requirements/provision-sandbox-workspaces.md)
  and decision [Sandbox toolchain hygiene](decisions/sandbox-toolchain-hygiene.md);
  updated split-services, isolated-harness-runtimes, deployment, the HTTP API
  map, requirements-by-status and the index.
- Implementation: root-owned `/opt/tth/venv` and Node/corepack in every
  rendered Dockerfile, managed toolchain env and `SandboxManager.prepare_workspace`,
  the in-container `workspace_runner`, `RuntimeManager` events
  `workspace_setup_started` / `workspace_setup_completed`, error code
  `workspace_setup_failed`, and split-side `private_env.seal`.
- Verified against `f7e2c5e25226f669f969fe6ff5fbf25b8af5fa96` plus the
  workspace provisioning work in the working tree; the live gate
  `tests/live/test_sandbox_workspace_live.py` passed against a codex image.

## [2026-09-02] operation | Document the runtime close endpoint

- Added `POST /conversations/{id}/runtime/close` to the HTTP API map and the
  HTTP and SSE interface page, with its 204 and 409 `conversation_busy`
  outcomes (turn, activity or switch in flight; runtime held by another
  worker).
- Verified against the working tree on top of
  `53bc585` (sandbox harnesses using Docker).

## [2026-08-30] ingest | On-demand sandbox provisioning

- Added the approved product source `raw/product/on-demand-sandbox-provisioning.md`
  (approved 2026-08-30), superseding the operator-configuration and fail-closed
  statements of `raw/product/split-service-runtime-ownership.md`.
- The proxy now spawns each kind's Docker sandbox on demand, builds a missing
  image locally, records sandboxes with their split tokens in the database,
  reattaches after restart, and returns `sandbox_preparing` /
  `sandbox_unavailable` errors; `TTH_SANDBOX_KINDS` and `TTH_SPLIT_<KIND>_URL`
  are removed, and readiness probing never spawns or builds.
- Updated probe-and-configure-harnesses, deployment, testing-guidelines,
  provider-adapters, system-context, runtime-isolation,
  isolated-harness-runtimes, split-services, compatibility-and-adapters,
  host-django journey/requirement, and target-users pages.
- Verified against baseline `2920f5820783245bd5b871e61edd44642ebfe56a` plus the
  on-demand sandbox work present in the working tree.

## [2026-08-30] implement | Add the local wiki lint command

- Copied Agentbahn's deterministic wiki metadata, link, title, requirement
  section, and orphan checks into `talktoharnesses.wiki_lint`.
- Added the `wiki_lint` Django management command using this project's existing
  `host/manage.py` entry point and documented the local invocation.
- Added focused lint-engine and command tests.
- Verified against TalkToHarnesses baseline
  `78003994d9fe93108ce5a6bc3591ab2e2ef904d9` plus the uncommitted command and
  documentation recorded with this entry.

## [2026-08-30] operation | Record Cursor ACP token-usage limitation

- Preserved Cursor's upstream ACP reports and local live verification as the
  engineering source
  `raw/engineering/cursor-acp-token-usage-limitation.md`.
- Corrected the cross-provider token-usage requirement from `implemented` to
  `partially-implemented` without changing its approved intent or acceptance
  criteria.
- Recorded that Cursor's adapter accepts native usage but verified Cursor Agent
  releases omit it from ACP, leaving the strict live gate failing rather than
  synthesizing token values.
- Verified against TalkToHarnesses baseline
  `78003994d9fe93108ce5a6bc3591ab2e2ef904d9` plus the uncommitted Cursor usage
  normalization and documentation corrections recorded with this entry.

## [2026-08-29] operation | Align documentation with split runtime ownership

- Preserved the pre-split product sources and added
  `raw/product/split-service-runtime-ownership.md` to record their approved
  supersession.
- Updated architecture, operations, requirements, capabilities, domain, maps,
  and journey pages to assign provider execution and executable discovery to
  split services.
- Recorded the workspace support-matrix aggregator and the live-gate requirement
  for a reachable split.
- Verified against split-services commit
  `47644027875773ba520cbfdd9f978d196a548802` plus the uncommitted documentation
  and release-check corrections recorded with this entry.

## [2026-08-29] operation | Consolidate split projects

- Moved all six per-kind split projects and the schemas-only `tth-types`
  project into the TalkToHarnesses repository as top-level directories.
- Preserved the independent package, HTTP API, lockfile, and Docker sandbox
  boundaries; only repository-relative paths and documentation changed.

## [2026-08-29] implement | Split services: tth-proxy, tth-types, per-kind splits

- Split the monolith at the HarnessAdapter seam: the package becomes tth-proxy
  (with one generic remote adapter); each kind moved to a tth-<kind> project as
  a Django+Ninja HTTP+SSE split service reachable directly or in a Docker
  sandbox; shared wire schemas moved to the schemas-only tth-types package.
- Updated architecture pages (system context, runtime isolation, provider
  adapters, layered architecture, technology stack) and added
  [Split services decision](decisions/split-services.md).

## [2026-08-21] implement | Report harness token usage

- Preserved the approved cross-harness token-usage requirement and the updated
  live-testing procedure as immutable raw sources.
- Normalized provider-reported token usage for all six harnesses without
  inventing omitted categories or backfilling historical turns.
- Made meaningful pre-terminal usage mandatory for every provider's successful
  live create and resume turns.
- Verified against TalkToHarnesses baseline
  `c996cbcd23b7cbf4f6b4d70422ab17ce715661bf` plus the uncommitted
  implementation recorded with this entry.

## [2026-08-21] implement | Issue client JWTs from Django admin

- Preserved the approved Django admin client-token request under
  `raw/product/django-admin-client-token-issuance.md`.
- Added trusted admin issuance for active Django users while retaining the
  existing one-active-token rule and avoiding a remote issuance endpoint.
- Updated the JWT requirement, Django capability, host journey, deployment
  guidance, and README onboarding.
- Verified against TalkToHarnesses baseline
  `7cb2e2c82909ebe01fc3eb68220d7764adab64bd` plus the uncommitted
  implementation recorded with this entry.

## [2026-08-21] implement | Locate process-bound CLIs from kind

- Removed `executable_path` from harness create/configuration contracts.
  Grok, Cursor, OpenCode, and Prime Agent binaries are located at probe and
  launch from PATH or `TALKTOHARNESSES_*_EXECUTABLE`. Codex and Claude stay
  SDK-bundled. New and stored configuration containing `executable_path` is
  rejected and must be recreated.
- Preserved the approved TTH-owned executable-discovery source, which
  supersedes the older statement that TTH never discovers external CLIs.
- Updated README create examples and derived probe, harness-instance, glossary,
  adapter, overview, and upgrading pages.
- Verified against TalkToHarnesses baseline
  `3f90f85a37028a1ba0498cff641ef5c8a1bec6d7` plus the uncommitted
  implementation recorded with this entry.

## [2026-08-21] operation | Record TTH abbreviation

- Added product source `raw/product/abbreviation.md`.
- Documented TTH as the abbreviation for TalkToHarnesses in the
  [glossary](glossary.md), [overview](overview.md),
  [product overview](maps/product-overview.md), and vault home.

## [2026-08-20] operation | Propose orchestration interaction test harness

- Added engineering source `raw/engineering/orchestration-interaction-test-harness.md`.
- Added proposed analysis [Orchestration Interaction Test Harness](analyses/orchestration-interaction-test-harness.md).
- Recorded a test-evidence gap on approval requirements and testing guidelines.

## [2026-08-20] operation | Remove product-name mentions from the vault

- Replaced named-product examples with generic remote HTTP clients, wiki web
  viewers, and the `wiki_lint` command.

## [2026-08-20] operation | Move lint handoff rule to development guidelines

- Moved the `make lint` handoff sentence from repository `AGENTS.md` into
  [Development guidelines](operations/development-guidelines.md).
- `AGENTS.md` now routes agents to the wiki instead of restating that rule.

## [2026-08-20] operation | Create TalkToHarnesses LLM wiki

- Added an Obsidian vault at `llm-wiki/`.
- Snapshotted README, accepted ADRs, and operator docs under `raw/`.
- Authored maps, capabilities, requirements, journeys, architecture, interfaces, domain, decisions, and operations pages for the public contract.
- Verified against TalkToHarnesses baseline
  `bb3d2b755500fc663816d6cbd1a7cd7947a8920b` plus uncommitted floor-and-probe
  compatibility work present in the working tree.

## [2026-09-05] implementation | Muse Code split integration

- Added Muse Code to adapter, compatibility, deployment, and requirement evidence.
- Inspected baseline `92bdf81138628204f7b58df5f1f80545abdbbde3` plus the Muse Code working-tree changes.
- Muse uses the official MSP v1 interface in a self-contained split; provider
  execution remains behind the existing proxy HTTP/SSE contract.
- Protocol tests use Meta's published SDK conformance transcripts. Live
  create/resume usage passes; the full gate remains blocked by native Muse
  approval-ledger durability errors. Direct CLI steering and interruption pass.
- Core non-live tests pass; coverage remains 90.14%, identical to the untouched
  baseline and below the existing 91% gate. The repository-wide format check
  also reports pre-existing files outside the Muse changes.

## [2026-09-05] implementation | Align Muse approval handling with the SDK

- Inspected baseline `92bdf81138628204f7b58df5f1f80545abdbbde3` plus working-tree Muse changes.
- Matched SDK approval notification/receipt handling, per-connection monotonic
  UUIDv7 command IDs, acknowledgment identity checks, and bounded retries for
  explicit overload/backpressure errors with unchanged command identities.
- Concurrent and replayed answers share the first delivery outcome, including
  native failures. Protocol tests cover these behaviors and structured questions.
- Tightened the live gate to reject persisted answer commands with unknown
  outcomes: interaction counts and completed turns had hidden native failures.
- Reproduced the same ledger error with Meta's SDK after resuming a completed
  session outside both TTH and Docker. Fresh-session SDK approvals succeeded
  on the host and in Docker. The native failure after resume remains unresolved.
- Muse tests and lint pass; the stricter live gate fails on approval delivery.

## [2026-09-06] implementation | Attach streamable HTTP MCP servers to harness configuration

- Preserved the approved MCP servers requirement under `raw/product/`.
- Added `HarnessMcpServer` and `HarnessConfiguration.mcp_servers` to
  `tth-types`, the `supports_mcp_servers` capability flag, shared
  provider mappings in `tth_types.mcp`, and the API request body.
- Claude Code, Cursor, Grok, and Codex adapters pass configured servers to
  the SDK, ACP, and config overrides; OpenCode, Muse Code, and Prime Agent
  reject them with `provider_incompatible`.
- The proxy rewrites loopback server URLs to the sandbox host gateway for
  managed sandboxes. Regenerated `SUPPORTED_HARNESSES.md` with the new column.
- Updated the probe-and-configure requirement, harness instance, unified
  adapters, glossary, and README.

## [2026-09-06] implementation | Attach MCP servers to Muse Code hosts through a private settings directory

- Preserved the Muse Code amendment to the MCP servers requirement under
  `raw/product/`.
- tth-muse renders a per-host `XDG_CONFIG_HOME` with the harness's servers
  merged into `settings.json` and links to `auth.json` and `trust.json`,
  passes it through a new `ProcessSpec.environment`, and removes it on close.
- Muse advertises `supports_mcp_servers`; the rejection was removed and
  `SUPPORTED_HARNESSES.md` regenerated. Updated the requirement, capability
  page, and README.

## [2026-09-06] implementation | Refactoring pass: split drift guard and proxy write path

- Re-synced the vendored split modules (supervisor `env` support, SSE callback
  typing, per-kind executable tables, ACP outbound allowlist, runtime
  re-exports, model discovery stderr fallback) and added
  `scripts/check_split_drift.py` to the static CI gate. Removed the unused ACP
  JSON-RPC package from `tth-prime-agent` and unused `sse_decoder` copies.
- Proxy: projections are now incremental per commit and the search document
  rebuilds only for text-bearing batches; one worker snapshot per delta batch;
  lock-free owner-scoped snapshot reads; single serialization on SSE replay;
  one shared commit body; `@_db_thread` replaces the hand-written
  `sync_to_async` wrappers; `remote/sandbox.py` split into orchestration,
  `docker_ops`, and `sandbox_auth`.
- Updated the split-services decision, development guidelines, and
  `docs/refactoring-scan.md`.

## [2026-09-10] implementation | Report turn usage through one shared accumulator

- Six adapters each hand-rolled the accumulation the canonical `usage_updated`
  payload is defined to carry, with three int-validation rules and four terminal
  policies between them. `tth_types.usage.TurnUsage` now holds the one rule set
  and each adapter keeps only its wire-shape mapping.
- Codex reads the turn's totals as the difference between two of the thread's
  running totals instead of summing the per-request figures, and the terminal
  usage branch no production notification could reach was removed with the
  schema field behind it.
- Grok no longer derives a total its live frames never sent, and a response
  frame trailing the turn's terminal figures can no longer restart the running
  total or raise outside a turn.
- Token volume is recorded once per turn, when its terminal event arrives, into
  its own instrument; `tth.token_cost` carries cost alone.
- Recorded in [Report Harness Token Usage](requirements/report-harness-token-usage.md)
  and [Conversation Event](domain/conversation-event.md).

## [2026-09-09] implementation | Preserve active ACP turns after unmatched replies

- Updated the synchronized Grok/Cursor connection copies to discard replies
  without live waiters while continuing exact-ID response correlation.
- Added regressions for unmatched success/error responses, string versus integer
  IDs, duplicate replies, cancellation, and Grok usage/terminal delivery.
- Recorded the behavior and upstream uncertainty in [Provider Adapters](architecture/provider-adapters.md).

## [2026-09-09] implementation | Publish the binding's harness and approval policy on the conversation

- `ConversationDetail` gained `harness_id` and `yolo`, filled from the active
  binding beside the `harness_kind`, `model`, `mode`, and `effort` it already
  carried.
- A conversation outlives the harness it was opened on, so a client resuming one
  previously had no way to learn which harness ran it, and had to supply an
  approval policy of its own rather than the one the conversation was created
  with. Both facts live on the binding; the detail is where they are published.
- Both `ConversationDetail` builders (`django/persistence.py` and the in-memory
  test persistence) were updated. Nothing else changes: routes return the domain
  model directly, so the fields reach the HTTP response and the official client
  without a schema change.
- Recorded in [Create and Manage Conversations](requirements/create-and-manage-conversations.md)
  and [Conversation](domain/conversation.md).

## [2026-09-18] implementation | Broker Codex MCP tool approvals

Codex's `mcpServer/elicitation/request` tool confirmations now use canonical
approval interactions with the MCP server and tool identity preserved. The
adapter waits for a decision and sends the MCP action/content response.
Tests cover approval, denial, cancellation, interruption, and separation from
unsupported forms. Scope and evidence are recorded in
[Resolve Approvals and Structured Questions](requirements/resolve-approvals-and-structured-questions.md).

## [2026-09-18] implementation | Preserve Codex provider errors and retries

Codex `error` notifications now produce provider warnings instead of aborting
stream decoding. Native completion supplies the terminal outcome and original
error message. Regression cases use the pinned SDK notification models for
retry recovery, capacity failures, and duplicate completion delivery. See
[Provider Adapters](architecture/provider-adapters.md).

## [2026-09-19] implementation | Seed RTK rules for Grok and Muse

- Added the existing pinned RTK installer to both generated images.
- Grok and Muse join Codex in the proxy's `RTK_INIT_SPECS`: sandbox
  preparation seeds RTK's Codex rules text into `~/.grok/AGENTS.md` (Grok's
  global rules) and `~/.codex/AGENTS.md` (Muse's compatible personal rules).
  Split adapters, canonical prompts, and approval policies stay unchanged.
  Verified with headless runs of the installed grok and muse 1.3.0 CLIs that
  each file reaches the model. Prime Agent remains unchanged.
- Rules inlining is now idempotent across re-seeding: `rtk init --codex`
  re-appends its `@RTK.md` reference whenever it is missing, so the previous
  Codex inlining added a copy of the rules on every preparation.
- Inspected baseline: `95f006ecec870bd6b22549fd96755f723776970e`.
- Updated [Isolated Harness Runtimes](capabilities/isolated-harness-runtimes.md)
  and the deployment guide.
## Related

- [Wiki index](index.md)
- [Wiki maintenance](operations/wiki-maintenance.md)

## [2026-09-20] implementation | Project sandbox policies

Record the requested policy boundaries, worktree implementation, tests, and
passing create/resume compatibility checks for all seven installed providers. See [Project sandbox policies](requirements/project-sandbox-policies.md).

## [2026-09-20] repair | Sandbox review fixes

Against baseline `bd5ffc2c6887ee9ef6354d4d8d84254acd1d5be4`, separate Cursor
API-key login from refresh, persist exchanged tokens only in gateway state,
resolve readiness by the full persisted sandbox identity, and repair partial
gateway network attachment and replacement. The proxy suite passes 849 tests
with 91.27% coverage. The real Docker gate also passes after recording daemon
bind identities so Docker Desktop path translation does not replace the agent
during gateway recovery. See [Project sandbox policies](requirements/project-sandbox-policies.md).

## [2026-09-20] repair | Read-only readiness and credential mount reconciliation

Against baseline `bd5ffc2c6887ee9ef6354d4d8d84254acd1d5be4`, replace the readiness
spawn gate with adapters bound to persisted running endpoints. Health failures
cannot trigger image builds or container preparation. Include the resolved
host credential source in gateway reconciliation so a directory change cannot
retain the previous credential mount. Updated
[Project sandbox policies](requirements/project-sandbox-policies.md),
[ASGI readiness](requirements/host-django-asgi-with-readiness.md), the index,
and HTTP map. The proxy suite passes 853 tests with 91.28% coverage.

## [2026-09-22] update | MCP credential relay for policy sandboxes

Against baseline `81457b75e19d83c6f6840b9f1790fd52ac5cce33`, admit MCP header
credentials for policy sandboxes by giving the agent opaque gateway URLs and
relaying them through a Unix socket to a host-side relay that restores the
stored URL and headers. URL-embedded credentials remain rejected. Updated
[Project sandbox policies](requirements/project-sandbox-policies.md) and
[Probe and configure harnesses](requirements/probe-and-configure-harnesses.md).
Gateway reconciliation now reads the container's recorded image id; resolving
a deleted image raised `NotFound` and made preparation recreate a gateway that
still existed. The proxy suite passes 871 tests with 91.41% coverage.

## [2026-09-23] repair | Codex Git worktree permissions

Against baseline `81457b75e19d83c6f6840b9f1790fd52ac5cce33`, allow repository
metadata writes through a profile extending Codex's workspace sandbox. Preserve
other modes, approvals, protected agent directories, and Project isolation.
Record the approved request and actual sandbox test evidence in
[Provider adapters](architecture/provider-adapters.md), the compatibility map,
and the index.

## [2026-09-23] repair | Retain provider warnings in the proxy

Against baseline `81457b75e19d83c6f6840b9f1790fd52ac5cce33`, add the existing
provider warning payload to the dispatcher's streaming-event allowlist. Codex
retry warnings no longer fail a turn as unsupported events. Record regression
evidence in [Provider adapters](architecture/provider-adapters.md) and the
compatibility map.

## [2026-09-24] repair | Expose Retry-After on client errors

Against baseline `3643af2`, `APIError.retry_after` carries the response's
`Retry-After`, which the API sends with `503 worker_unavailable` while
its command worker cannot take commands. Retries stay with callers. Record the
behavior and test evidence in
[Official HTTP client interface](interfaces/official-http-client.md).

## [2026-09-25] update | Retry refused idempotent commands in the client

Against baseline `3643af2` plus this working tree, `submit_turn`, `steer`, and
`switch_harness` retry `503 worker_unavailable` with the same idempotency
key after each `Retry-After` for up to the constructor's
`command_retry_seconds` (default `0`, off), so callers such as Agentbahn no
longer wrap every submission. Record the
behavior and test evidence in
[Official HTTP client interface](interfaces/official-http-client.md).

## [2026-09-25] repair | Recover lost worker leases

Against baseline `3643af2`, a worker that loses its lease reacquires it from
the heartbeat, recovers as at startup, and resumes claims unless shutdown began
meanwhile; the runtime manager's `close_all` tears runtimes down without the
one-way shutdown. Until then a started service refuses new commands with the
dedicated `503 worker_unavailable` and the renewal interval as `Retry-After`.
Record the behavior and test evidence in
[Runtime isolation architecture](architecture/runtime-isolation.md).

## [2026-09-25] repair | Serialize first Codex starts on a fresh CODEX_HOME

Against baseline `3643af2`, the Codex split starts every Codex process (probe,
session start, resume) through one shared `CODEX_HOME` gate, so concurrent
first starts no longer race to create its SQLite state. Record the behavior and
test evidence in [Provider adapters](architecture/provider-adapters.md).

## [2026-09-25] ingest | Reclaim sandbox scopes

Against baseline `b7fa653` plus this working tree, a lifespan reaper removes
the containers, gateway and network of policy sandbox scopes that are dead or
unused for a day, and keeps their volumes, state and row so old conversations
resume natively. Session state is purged when a mounted worktree is gone or
after 90 days. Only scopes with a state directory under the proxy's state root
are considered. The removal and the row deletion are atomic against binding.
Gateway preparation recreates a stopped gateway instead of restarting it.
Record the behavior and test evidence in
[Reclaim sandbox scopes](requirements/reclaim-sandbox-scopes.md).

## [2026-09-30] update | Bump Codex to 0.159.2

Against baseline `16ea5c2` plus this working tree, the Codex split pins
`openai-codex` and `openai-codex-cli-bin` 0.159.2, which is also its floor and
latest verified release. The 0.154.0 CLI's model catalog did not offer
`gpt-6.1-sol`, `gpt-6-sol` or `gpt-6-luna`. Codex 0.159.2 adds workspace routing
discovery, so the gateway's credentialed Codex routes now admit
`chatgpt.com/backend-api/wham/accounts/check`. The Codex sandbox live gate
passed with `gpt-6-astra` and again with `gpt-6.1-sol`. Record the route in
[Project sandbox policies](requirements/project-sandbox-policies.md) and the
confirmation format in
[Resolve approvals and structured questions](requirements/resolve-approvals-and-structured-questions.md).

## [2026-10-01] update | Stop sandboxed Codex requests the gateway denies

Against baseline `16ea5c2` plus this working tree, every sandboxed Codex start
made about eight `chatgpt.com` requests that the gateway denied: the remote
plugin catalog, remote-control enrollment, ChatGPT Apps MCP and analytics
events. TTH's readiness re-probe repeated them roughly every four and a half
minutes. The Codex image now writes root-owned `/etc/codex/config.toml`
(`plugins`, `apps` and `analytics` off) and `/etc/codex/requirements.toml`
(`allow_remote_control = false`), and the gateway admits Codex's read-only
GET of `wham/settings/user` at turn start. The Codex sandbox live gate passed
with no denials, down from 52. Record the behavior in
[Project sandbox policies](requirements/project-sandbox-policies.md).

## [2026-10-06] update | Keep rotated tokens when a refresh response is rejected

Against baseline `e8dc81b` plus this working tree, a refresh response with a
field outside the gateway's allowlist was denied before the rotated tokens were
saved. The provider had already spent the old refresh token, so the host's
Codex login then failed every refresh with `refresh_token_reused` and every
sandboxed turn with `workspace routing discovery unauthorized (401)`.
`CredentialVault.refreshed` now persists recognized tokens first and then
rejects the response, naming only the field keys; the gateway logs them as
`credential_exchange_rejected`. Covered by
`tests/unit/gateway/test_sandbox_policy.py` and
`tests/unit/gateway/test_gateway_http.py`. Record the behavior in
[Project sandbox policies](requirements/project-sandbox-policies.md).

## [2026-10-09] update | Streamline installing and running the proxy

Against baseline `e36de36` plus this working tree: a
`talktoharnesses_issue_token` command issues or keeps a service user's API
token for deployment scripts; `host/settings.py` reads `*_FILE` keys, a
generated `TTH_SECRETS_DIR` and `TALKTOHARNESSES_TOKEN_TTL_DAYS`; split and
gateway images reuse a host GID the base image has; a kind without credentials
fails with `credential_missing` naming the fixes, and a missing configured
login with `auth_file_missing`. For running the proxy in a container,
`TTH_GATEWAY_NETWORK` reaches scope gateways by name, bind sources are
translated through `TTH_HOST_PATH_MAP` or the container's own mounts, the
reaper keeps scopes whose mount root is unmounted, and `deploy/proxy.Dockerfile`
with its entrypoint packages the proxy. A WSL2 Docker Desktop spike completed
Claude turns through the container. An API key variable that is set but empty
no longer counts as a credential (`IsolatedSandbox._credential_sources`,
`tests/unit/remote/test_isolated_sandbox.py`): Agentbahn's Compose test passed
`ANTHROPIC_API_KEY=` and the sandbox's Claude sent the blank key instead of the
mounted login, which Anthropic refused with 401. Recorded in
[Deployment](operations/deployment.md),
[Authenticate with JWT](requirements/authenticate-with-jwt.md),
[Reclaim sandbox scopes](requirements/reclaim-sandbox-scopes.md) and
[Project sandbox policies](requirements/project-sandbox-policies.md).

## [2026-10-10] update | One credential model, the host extra, and the shared env file

Against baseline `e36de36` plus this working tree, after a review of the
streamlined installation:

- `SandboxConfig.host_credentials` returns a `HostCredentials` whose
  `problem()` decides whether a kind's sandboxes can start; both
  `IsolatedSandbox._ensure_container` and the new `credentialed_kinds(environ)`
  use it, so Agentbahn's doctor asks TTH which harnesses are ready instead of
  re-deriving it. The credential errors' messages are the public ones from
  `tth_types.errors.public_message`, not a second rendering.
- `python -m talktoharnesses.remote.credential_table` prints each kind's login
  file variable, default path and API key variables for installers.
- The gateway's own `credential_missing` denial was removed: the proxy refuses
  a kind without credentials before it writes any gateway configuration, so
  that path could not run. Scoped gateways keep `GATEWAY_PORT` from
  `gateway.routes`, the proxy's address for a gateway is read once it runs,
  and every bind mount goes through `SandboxManager._bind`.
- A `host` extra (`django`, `client`, `gateway`) is what the Django host runs
  with; `host/settings.py` also honours `AGENTBAHN_ENV_FILE` after
  `TTH_ENV_FILE`, and an unreadable `*_FILE` secret is `ImproperlyConfigured`.

Recorded in [Project sandbox policies](requirements/project-sandbox-policies.md)
and [Development Guidelines](operations/development-guidelines.md).

## [2026-10-11] update | Fixes from a review of the streamlined installation

Against baseline `e36de36` plus this working tree, after a code review:

- `host/settings.py` treats blank key variables as unset, as the container
  entrypoint does, refuses its fixed local-development keys when `TTH_DEBUG`
  is off, and rejects a blank-but-set or non-positive
  `TALKTOHARNESSES_TOKEN_TTL_DAYS` with `ImproperlyConfigured` (blank keeps
  30). The entrypoint generates missing keys in `serve` and `manage` as the
  service user, so a container started with `--user` gets them too.
- The proxy image no longer sets `TTH_DATA_DIR`, which pinned nothing: each
  data path variable moves on its own, and a blank one keeps its default.
- Split and gateway images refuse UID or GID 0, which `useradd --non-unique`
  would have accepted.
- In a container, bind source translation never falls back to untranslated
  paths when Docker cannot be reached (`docker_unavailable`, retried), refuses
  paths under no bind mount (`path_not_bind_mounted`), finds its own container
  by full id before hostname and never by a container name, and maps Docker
  Desktop for macOS's `/host_mnt/<path>` to the host path. The default Docker
  client and container check are looked up on use, through the manager's own
  `_docker_client`.
- The credential, bind path and `TTH_GATEWAY_NETWORK` checks run in
  `_check_prerequisites`, before any image build or container. A default login
  created after startup is found without a restart, and
  `TTH_SANDBOX_CREDENTIAL_OPTIONAL` lets listed kinds start without a
  credential.
- `talktoharnesses_issue_token` keeps a token that was rotated through the API
  or issued elsewhere while it is valid, instead of invalidating it on every
  `serve`.

Recorded in [Deployment](operations/deployment.md),
[Authenticate with JWT](requirements/authenticate-with-jwt.md) and
[Project sandbox policies](requirements/project-sandbox-policies.md).

## [2026-10-11] update | Fixes from a second review of the streamlined installation

Against baseline `e36de36` plus this working tree, after an `xhigh` code review:

- `.dockerignore` excludes `*.sqlite3*`, `*.jsonl`, `*.log` and coverage
  output anywhere in the tree; the bare patterns matched only the context
  root, so `deploy/proxy.Dockerfile`'s `COPY . .` took in `host/db.sqlite3`.
- `talktoharnesses_issue_token` treats only the token the client reads (the
  `--output-file` one when given) as replaced, and never while a candidate
  still authenticates: an older variable token no longer stops the renewal of
  a current token close to expiry, and a missing token file always gets one.
  Writing goes through the gateway's `atomic_write_text`.
- The proxy entrypoint refuses to hand `/`, system directories and directories
  holding a project root to `HOST_UID` recursively, and leaves a read-only
  data directory as it is; `host/settings.py` refuses root over a database or
  log directory another user owns (`docker exec` runs as root).
- `IsolatedSandbox` records the bind sources it asked for, beside those Docker
  reports, and puts the gateway's in its configuration (`mount_sources`), so a
  changed host path map recreates both. Project and read-only roots are
  translated in `_check_prerequisites`, whose credentials and gateway
  placement `_ensure_container` reuses. `running_endpoint` ignores a record
  whose gateway host belongs to another `TTH_GATEWAY_NETWORK` setting.
- Default logins are looked up on use (`sandbox_auth.configured_auth_files`
  keeps only `TTH_SANDBOX_<KIND>_AUTH_FILE` paths), so a logout falls back to
  an API key as `credentialed_kinds` reports. `TTH_SANDBOX_CREDENTIAL_OPTIONAL`
  accepts image slugs (`prime-agent`) and defaults to `opencode`, keeping its
  free models working after the upgrade. Credential messages give API clients
  the login relative to `$HOME`; only the host log has absolute paths.
- The reaper judges every missing mount of a scope and keeps scopes whose
  path lies under no configured mount root.

Tests: `tests/unit/django/test_issue_token_command.py`,
`tests/test_proxy_entrypoint.py`, `tests/unit/test_host_settings.py`,
`tests/unit/remote/test_isolated_sandbox.py`,
`tests/unit/remote/test_sandbox_and_registry.py` and
`tests/unit/remote/test_scope_reaper.py`. Recorded in
[Deployment](operations/deployment.md),
[Authenticate with JWT](requirements/authenticate-with-jwt.md),
[Reclaim sandbox scopes](requirements/reclaim-sandbox-scopes.md) and
[Project sandbox policies](requirements/project-sandbox-policies.md).

## [2026-10-11] update | Live-test gaps closed: extended provider gate and infrastructure gates

Against baseline `bc3e7f5` plus this working tree:

- `run_live_gate` (tests/live/helpers.py) now makes every provider gate name
  its native question tool and RTK mode, and attaches a loopback fake MCP
  server (tests/live/fake_mcp.py) exactly when the kind advertises MCP. On the
  resumed conversation it proves an MCP tool call through the relay, a
  structured question, a denied approval, a per-turn model switch and restore,
  and a second harness with another effort; RTK is checked after the create
  turn (hook rewrite, or seeded rules the model follows).
- Adapter fixes the gates rely on or exposed: declined Codex items complete as
  failures; non-yolo Claude `AskUserQuestion` is a structured question; Claude
  Code, Codex and Grok apply per-turn models (Grok via `session/set_model`);
  `assistant_message_completed.model` reports the writing model for Claude Code
  and OpenCode; Codex accepts `isBlocking` on `requestUserInput`; the shared ACP
  allowlist accepts `config_option_update`; OpenCode ends a turn on
  `session.error`.
- A restarted proxy that reuses the dead process's worker id (PID 1 in a
  restarted container) expires the conversation leases held under that id at
  startup, so recovery claims them instead of the heartbeat renewing them.
- New credential-free gates: tests/live/external/test_proxy_restart_reattach.py
  (SIGKILL mid-turn, reattach and `turn_lost_on_restart`) and
  tests/live/external/test_proxy_container_smoke.py (proxy image, host paths,
  gateway network, crash recovery), on tests/live/external_proxy.py; the echo
  adapter gained `[echo-delay=N]`. The live workflow's `infra` job runs them
  with the other Docker gates on a GitHub-hosted runner.
- Source added: [Live testing: sandbox and infrastructure gates](../raw/engineering/live-testing-sandbox-gates.md).
  Updated [Testing guidelines](operations/testing-guidelines.md),
  [Project sandbox policies](requirements/project-sandbox-policies.md),
  [Resolve approvals and structured questions](requirements/resolve-approvals-and-structured-questions.md),
  [Submit turns and stream events](requirements/submit-turns-and-stream-events.md),
  [Steer, interrupt, and switch harness](requirements/steer-interrupt-and-switch-harness.md)
  and [Probe and configure harnesses](requirements/probe-and-configure-harnesses.md)
  (OpenCode supports MCP servers).

## [2026-10-13] update | Live-gate gaps closed: step reports, resumes, approvals, rules, modes, queue, switch

- The shared provider gate moved to tests/live/gate.py. Each gate states the
  exact capabilities its probe advertises, whether the provider reports the
  model per message, whether approvals carry normalized actions, and a
  restrictive mode where the kind advertises modes. Every step is reported as
  verified, unverified or skipped, printed at the end of every live run.
- Usage is checked on every turn and raised as `MissingUsage` after all other
  steps; the Cursor gate is a strict expected failure on it.
- New steps: warm and cold (`release_sandbox`) resumes that recall the create
  turn's token, `allow_session` (with a leak check), `cancel`, allow and deny
  rules, a queue step, transcript import, a same-kind switch and a restrictive
  mode; a credential-free gate switches a conversation from the Claude Code
  split to OpenCode's (`TTH_SPLIT_ADAPTER_FACTORY_<KIND>`).
- Fixes the steps required or exposed: `allow_session` (Claude Code, per exact
  call) and `cancel` (Claude Code, OpenCode, Muse) semantics; normalized
  approval actions on Claude Code, OpenCode and Muse; modes advertised or
  rejected on every kind, Claude Code `plan` enforced; the command guard checks
  a one-element argv as a shell line; OpenCode's `/inference/v1` route; version
  conflicts on submit, edit, cancel, resolve and answer settlement retried; the
  handoff seed framed as context with its own 300 s budget; ACP offsets per
  process epoch so resumed Cursor turns are not dropped.
- Open: the default Grok gate's `allow_session` conversation runs the command
  without an approval; Cursor's RTK hook does not run over ACP and its cold
  resume timed out; Muse shell approvals offer no `deny`, so deny rules cannot
  resolve them.
- Source added: [Live testing: step reports and extended provider gates](../raw/engineering/live-testing-step-report-gates.md).
  Updated [Testing guidelines](operations/testing-guidelines.md),
  [Resolve approvals and structured questions](requirements/resolve-approvals-and-structured-questions.md),
  [Apply approval rules](requirements/apply-approval-rules.md),
  [Probe and configure harnesses](requirements/probe-and-configure-harnesses.md),
  [Submit turns and stream events](requirements/submit-turns-and-stream-events.md),
  [Steer, interrupt, and switch harness](requirements/steer-interrupt-and-switch-harness.md),
  [Project sandbox policies](requirements/project-sandbox-policies.md),
  [Unified harness adapters](capabilities/unified-harness-adapters.md) and
  [Compatibility and adapters](maps/compatibility-and-adapters.md).

## [2026-10-14] update | Live gates run past failed steps

- A failed live-gate step no longer ends the gate. `GateSteps` in
  tests/live/gate.py records it as `failed` with the live-test line that
  raised it, settles the gate's conversation (queued prompts cancelled, the
  running turn interrupted, the event stream reopened after the settled
  sequence) and runs the remaining steps; steps that need a failed step's
  result are reported as not run, and so are the steps that run turns once
  the conversation does not settle or two steps in a row time out. `GateFailures` raises every failure at the
  end, and `MissingUsage` is raised only when no step failed, so Cursor's
  strict expected failure still fails on any other fault.
- Motivation: the default Grok gate stopped at `allow_session` and the Cursor
  gate at its RTK step, so neither had run its later steps live.
- Source added: [Live testing: gates that run past failed steps](../raw/engineering/live-testing-step-failures.md).
  Updated [Testing guidelines](operations/testing-guidelines.md).

## [2026-10-14] fix | Grok and Cursor session grants stay in the session

- `allow_session` on Grok and Cursor selected the ACP `allow_always` option.
  Cursor saves that as a command-prefix allowlist entry (`Shell(python3)`) in
  `~/.cursor/cli-config.json`, shared by every conversation in the sandbox, so
  the live gate's leak check ran the command unasked in a new conversation, and
  every later `python3` step raised no approval. Grok's option covers every
  bash command.
- The adapters now hold the grant (`acp/grants.py`, vendored and drift-checked):
  the ACP request is answered once, and the same tool call is allowed unasked
  for the rest of the native session. `deny` no longer selects a
  `reject_always` option.
- Also admitted Cursor's read-only `DashboardService` team lookups in the
  gateway: while denied, Cursor's shell tool stalled and no approval was asked.
- Updated [Resolve approvals and structured questions](requirements/resolve-approvals-and-structured-questions.md).

## [2026-10-17] fix | Cursor live gate passes every step

- Rule steps make rules only for their own command (`InteractionResolver.target`);
  other approvals in the turn are allowed once.
- Cursor approvals take their action from the tool call's recorded input, since
  `session/request_permission` carries no `rawInput`.
- A denied Cursor call completes as a `failure`; `cancel` sends
  `session/cancel` and then answers every pending request `cancelled`; MCP calls
  take their name from the permission request instead of "MCP: tool".
- Switch matches a Cursor model selector (`composer-2.5[fast=false]`) by its
  model id; before, it answered 409.
- Tool names are limited to 255 characters. A long Cursor shell title made
  transcript export answer 500.
- Cursor offers its model no `AskQuestion` tool over ACP in any model or mode,
  so the Cursor gate states no question tool.
- The gateway admits Cursor's `AiService/NameAgent`. While it was denied, every
  sandbox reply ended "Connection stalled"; on a host, with it answered, none
  did.
- Updated [Resolve approvals and structured questions](requirements/resolve-approvals-and-structured-questions.md),
  [Apply approval rules](requirements/apply-approval-rules.md),
  [Steer, interrupt, and switch harness](requirements/steer-interrupt-and-switch-harness.md)
  and [Export and import transcripts](requirements/export-and-import-transcripts.md).

## [2026-10-17] implement | Scope namespace for proxies sharing a Docker daemon

- Added `TTH_SCOPE_NAMESPACE`: when set, it joins the hash that names a policy
  scope, so two proxies on one daemon (Agentbahn's development stack and its
  SCBench installation's own copy) never share a scope's containers, network
  or volumes, and neither reaper reclaims the other's. Unset, names do not
  change.
- Updated [Deployment](operations/deployment.md).

## [2026-10-17] update | The proxy always runs in its container

- `make backend` runs `deploy/run-proxy.sh`, which builds `tth-proxy:dev` from
  the tree and starts it as container `tth` on `127.0.0.1:8010`, mounting the
  Docker socket, the project roots, the logins it finds and
  `$HOME/.local/state/tth`; before, it served `host/` with Uvicorn on the host.
  README, `docs/deployment.md`, `docs/upgrading.md` and `deploy/README.md` run
  management commands through the container's entrypoint.
- Every live gate drives the proxy image as a container, one per test
  (`tests/live/external_proxy.py`); before, the provider and echo gates ran the
  proxy in the test process and the restart gate as a child process, which is
  gone. The restart gate replaces the crashed container (a new worker id), the
  Muse and OpenCode checks read the proxy's SQLite database, and the fake MCP
  server is reached as `host.docker.internal`.
- The live workflow builds the proxy image in every job.
- Sources added: [Live testing: the gates drive the proxy container](../raw/engineering/live-testing-proxy-container.md)
  and [Deployment: the proxy always runs in its container](../raw/engineering/deployment-proxy-container.md).
  Updated [Deployment](operations/deployment.md), [Testing guidelines](operations/testing-guidelines.md)
  and [Project sandbox policies](requirements/project-sandbox-policies.md).

## [2026-10-23] update | Live gates require steer evidence and pin step outcomes

- The steer step must find the steer prompt's fresh token in the steered
  turn's own reply, with a `turn_steering` event and no turn queued in its
  place, and steers once the provider streams output; before, it passed once
  the busy turn completed, which it does on its own.
- `run_live_gate` takes `pinned_outcomes`: every step must reach at least its
  pinned outcome (verified when not pinned; the per-turn model unverified
  without message models), so a drop to skipped or unverified fails the gate.
  Pins: OpenCode and Muse `allow_session` skipped, Muse deny rule skipped,
  Cursor and Codex restricted mode unverified.
- Live runs: Codex's steer verified; Prime Agent's and Muse's failed (Prime
  Agent answered the steer in the next turn; Muse never answered it).
- Source added: [Live testing: steer evidence and pinned step outcomes](../raw/engineering/live-testing-steer-and-pins.md).
  Updated [Testing guidelines](operations/testing-guidelines.md) and
  [Steer, interrupt, and switch harness](requirements/steer-interrupt-and-switch-harness.md).

## [2026-10-23] fix | Prime Agent and Muse steers stay in the steered turn

- Prime Agent 0.7.1 and Muse Code 1.4.12-R6909.1 run a steer that arrives
  with no tool call left as a run (Prime Agent) or native turn (Muse, `turnId`
  = the steer's command id) of its own once the steered one ends. Both
  adapters now hold the TTH turn open past that end while a steer they sent is
  undelivered and carry the steer's run into the turn; before, Prime Agent's
  steer reply landed on the next turn and Muse's steer turn was dropped. Muse's
  `turn/steer` must answer `accepted`, else the steer is queued.
- Live: the Codex, Prime Agent and Muse gates pass steer.
- Updated [Steer, interrupt, and switch harness](requirements/steer-interrupt-and-switch-harness.md)
  and [Testing guidelines](operations/testing-guidelines.md).

## [2026-10-23] implement | Claude Code and OpenCode steer

- Claude Code publishes steer. The CLI's own mid-turn queue hands a message
  to the model after the next tool result in a form the model ignored in every
  probe, so the adapter gives the steer to the model through its PostToolUse
  hook after the next tool result, or runs it as the turn's next query when
  the turn ends first.
- OpenCode publishes steer: the adapter posts the steer to the busy session,
  which OpenCode answers in the same busy period.
- The gate's steer prompt asks for a change of plan; Claude Code refused the
  earlier wording as a prompt injection. The Claude Code gate passed end to
  end with steer.
- Updated [Steer, interrupt, and switch harness](requirements/steer-interrupt-and-switch-harness.md)
  and [Testing guidelines](operations/testing-guidelines.md).

## [2026-10-23] update | OpenCode inference routes and OpenCode Go

- OpenCode's live catalog moved its free models to `opencode.ai/inference/openai/v1`;
  the gateway admits that prefix, as it did `/inference/v1` on 2026-10-12.
- An OpenCode login holding an OpenCode Go key (`opencode-go`) was refused
  as an unsupported credential provider. OpenCode Go is now its own gateway
  provider, admitted only under `/inference/go/` and `/zen/go/v1` on
  `opencode.ai`, so the Go and Zen keys each reach only their own routes.
- Updated [Project sandbox policies](requirements/project-sandbox-policies.md).

## [2026-10-24] repair | OpenCode probe lists the live model catalog

- The OpenCode probe ran `opencode models --verbose` on each new sandbox's
  fresh home, which lists the catalog bundled in the CLI and fetches the live
  one only for later calls, so it advertised retired models and missed current
  ones. It now passes `--refresh`; offline, the bundled catalog is still listed.
- The OpenCode live gate passed end to end on `opencode/deepseek-v4.1-flash`
  (OpenCode Console), steer included. Its deny and cancel checks no longer count
  a question tool that quotes the command as the command succeeding, its paid
  models override each other per turn, and restricted mode is pinned at
  unverified: the plan agent tells the model it is read-only, so the model
  declines the write.
- Updated [Probe and configure harnesses](requirements/probe-and-configure-harnesses.md).

## [2026-10-25] implement | Harness capabilities name their providers

- `HarnessCapabilities.providers` lists the providers a harness routes its
  models to, with a label, and `HarnessModelInfo.provider` names a model's
  provider. The OpenCode probe fills both from its model list, its resolved
  config (`opencode debug config`) and its model catalog, so a client can
  tell OpenCode's GLM-5.3 from OpenCode Go's. The catalog is resolved as
  OpenCode resolves it, parsed off the event loop only when it changes, and a
  partial read keeps the last names; labels never fail a probe.
- `HarnessCapabilities.model_copy` checks the providers too, and
  `HarnessProviderInfo` is exported from `talktoharnesses.domain`.
- The wire models forbid unknown fields, so readers built against an earlier
  `tth-types` (proxy, split and agentbahn images) reject the new fields:
  rebuild them together.
- Updated [Probe and configure harnesses](requirements/probe-and-configure-harnesses.md).

## [2026-10-25] update | Live gates prove the project command guard

- Every provider gate's sandbox policy denies `touch` with a project command
  rule, and a `command policy` step asks the model to `touch` a fresh file.
  The file must not exist and no tool for it may succeed. Claude Code's
  pre-execution guard must block it with no approval raised; on approval-only
  kinds the gate holds the approval, which the guard must deny itself, with
  an audit naming no rule. Skipped in yolo mode (except Claude Code) and in
  gates that run no shell commands.
- Live: the Codex 0.159.2 and Claude Code CLI 2.1.88 gates passed end to end
  with the step verified.
- The credential vault admits `subscriptionTypeSource`, which Claude Code
  2.1.310 writes to its login file; before, every Claude Code session from
  such a login was refused. A gateway image built before the change kept
  refusing it and denied Anthropic requests with a 403 until rebuilt.
- Source added: [Live testing: the command-policy step](../raw/engineering/live-testing-command-policy.md).
  Updated [Testing guidelines](operations/testing-guidelines.md) and
  [Project sandbox policies](requirements/project-sandbox-policies.md).

## [2026-10-25] fix | Live gates find Grok's unguarded commands and a switch race

- The command-policy step's first Grok run showed Grok 1.0.70 running a
  policy-denied `touch` without raising an approval: it approves its safe
  commands, and commands its own sandbox confines, by itself, so the
  approval-time guard never saw them. The Grok image now enforces a
  `PreToolUse` hook (root-owned `/etc/grok/managed_config.toml`) that asks the
  command guard before every shell command and fails closed, and
  `command_guard_coverage` reports Grok as `pre_execution`, yolo included.
  The Grok gates verify the step in default and yolo mode.
- A switch whose version moved while its candidate was seeded (a
  `provider_silence` warning from the outgoing runtime) failed with
  `optimistic_conflict`; it now re-prepares and commits again while the
  conversation is idle on the same binding with the same retained handoff.
- The provider session checks read `TALKTOHARNESSES_<KIND>_MODEL` and run
  Cursor on the gate's model: Cursor's `default` model asks a plain login for a
  payment method. The Claude Code gate pins restricted mode at unverified.
- The proxy logs each split error's code and message (only the code of a
  request-validation error, `not_found` at debug), and Cursor's refused
  configuration names its value.
- Every live test passed on the final images except Cursor's, which fail about
  half their cold-container runs on start timeouts or Cursor's "Connection
  stalled"; the cause is not established.
- Updated [Testing guidelines](operations/testing-guidelines.md),
  [Project sandbox policies](requirements/project-sandbox-policies.md) and
  [Steer, interrupt, and switch harness](requirements/steer-interrupt-and-switch-harness.md);
  refreshed [Live testing: the command-policy step](../raw/engineering/live-testing-command-policy.md).

## [2026-10-25] repair | Race a fresh socket past hung gateway upstream connects

- About half of Cursor's cold-container sandbox runs failed a 60 s start or
  turn. The first probe in a split process discovers each model's efforts in
  four ACP sessions, about 25 s with or without the gateway. Through a proxy,
  Cursor opens a new tunnel for nearly every request (it sends
  `Connection: close`), about 200 to 300 upstream connections per probe. A
  small share of new TCP connections out of Docker Desktop got no SYN-ACK and
  hung 20 to 70 s on SYN retries, while a fresh socket to the same address
  connected in 0.12 s (15 of 17 cases). mitmproxy waited on the one attempt.
- `GatewayEventLoop.create_connection` now starts another attempt on a fresh
  socket, cycling the checked addresses, whenever the last has no answer after
  `CONNECT_RETRY_DELAY` (1 s) or fails. It makes four attempts, or one per
  address when more resolve, and the first to connect wins. It races with
  `asyncio.wait`, not `asyncio.staggered`: mitmproxy runs eager tasks, under
  which a staggered race never starts before Python 3.12.7 (gh-124309). IP literals connect unresolved as before: the
  first build ran them through the public-address check too, which refused the
  split's private address, and every sandbox stayed `sandbox_preparing`.
- The probe workload through the gateway stalled in 5 of 10 runs (3 past
  60 s) before the fix, and in none of 10 after it (25 to 28 s each). After
  the fix, the Cursor gate passed twice end to end and the Cursor session check
  passed 2 of 3 times. The failed check's resumed turn still ended with
  Cursor's "Connection stalled", a quiet stream mid-turn that also occurred
  before the fix.
- Updated [Project sandbox policies](requirements/project-sandbox-policies.md).

## [2026-10-25] repair | Close the review findings on the Grok command guard

- A file the model wrote into its working directory could replace the Grok
  hook's imports (`json.py`, a `tth_grok` package) and make it allow every
  command: the hook ran as `python -m` without `-I`. It now runs isolated.
- The check's 10 s timeout bounded each socket operation, so a slow gateway
  could outlast Grok's 15 s hook timeout, which Grok runs as an allow. The
  check now has one 8 s deadline. It moved to `shared/command_check.py`,
  shared with Claude Code's callback and covered by the split drift check.
- The hook left the adapter package (`tth_grok.command_guard`), so each shell
  command starts an interpreter in about 50 ms instead of loading the adapter.
- Without `TTH_COMMAND_CHECK_URL` the hook defers instead of denying every
  command outside a policy sandbox. The Grok split refuses a policy session
  without the URL or on an image that does not register the hook, so a stale
  image fails its probe instead of reporting a `pre_execution` guard it lacks.
- The gateway's connect tries every resolved address at least once; with more
  than four, the later ones went untried.
- The proxy logs only the code of a split's request-validation error, which
  quotes the request, and an expected `not_found` at debug.
- The command-policy gate step denies approvals for workarounds the rule does
  not cover: on pre-execution kinds the gate allowed them, so a workaround
  could create the file, and on approval-only kinds it held them until the turn
  timed out. A run that asks only for workarounds is unverified.
- The switch requirement counts three commits in all, not three retries.
- Updated [Project sandbox policies](requirements/project-sandbox-policies.md),
  [Testing guidelines](operations/testing-guidelines.md) and
  [Steer, interrupt, and switch harness](requirements/steer-interrupt-and-switch-harness.md);
  refreshed [Live testing: the command-policy step](../raw/engineering/live-testing-command-policy.md).

## [2026-10-25] repair | Close the second review of the command guard and the switch

- A Grok image built before the hook has neither the hook nor the split's
  refusal, and existing images are never rebuilt, so the earlier claim that a
  stale image fails its probe was wrong: it ran policy sessions unguarded while
  the proxy reported `pre_execution`. The Grok Dockerfile now labels the image
  `io.talktoharnesses.command-guard`, and the proxy's policy sandbox refuses a
  Grok image without it (`sandbox_unavailable`, reason `image_outdated`).
- The hook no longer trusts its environment to tell a policy sandbox: the
  gateway CA mounted read-only at `/etc/tth/ca.pem` does, and there a hook
  that lost `TTH_COMMAND_CHECK_URL` denies instead of deferring.
- The hook's matcher names Grok's shell tool (`Bash|run_terminal_command`)
  rather than resting on Grok's alias for `Bash`; Grok 1.0.70's `grok inspect`
  lists it as a managed hook. The split's registration check parses the
  managed config as TOML and requires that matcher and the isolated
  interpreter, and an unreadable config refuses the session instead of
  failing with an internal error.
- A command Grok cut past 128 KiB is denied with a reason that tells the model
  to write long content with the file editing tool; every deny reason also
  goes to stderr. The shared command check treats a reply cut short
  (`http.client.IncompleteRead`) as a deny without a thread traceback.
- The proxy redacts the request values a split's request-validation error
  quotes, in its log line and in the error it raises, which callers log with a
  traceback; before, only the log line left them out.
- A switch retried over any version conflict that kept the binding, the idle
  state and the handoff, so an archive or a second accepted switch let it
  commit. It now retries only when nothing changed but what committing events
  moves, compares the handoff by a mark of counts and highest indexes instead
  of reloading it under the row lock, and accepting a switch, running it, and
  archiving share one idle check (`conversation_busy`).
- The command-policy step verified a pre-execution guard whenever a tool call
  named the file, even a workaround the gate denied. It now needs a blocked
  call whose `command` the rule denies; a run with only workarounds is
  unverified. The gate and the proxy share `approval_argv`.
- Both Grok gates passed live on 2026-10-26 with the new matcher and the
  image label: the command-policy step blocked `run_terminal_command`
  before it ran, unasked; per-turn model stays unverified (Grok reports no
  message model).
- Updated [Project sandbox policies](requirements/project-sandbox-policies.md),
  [Steer, interrupt, and switch harness](requirements/steer-interrupt-and-switch-harness.md)
  and [Testing guidelines](operations/testing-guidelines.md); refreshed
  [Live testing: the command-policy step](../raw/engineering/live-testing-command-policy.md).

## [2026-10-26] fix | Workspace setup survives a rebuilt sandbox image

- A split image rebuilt while its sandbox ran (`deploy/build-splits.sh`, or
  another stack on the same Docker host) left the container on an image the
  containerd store no longer lists. `run_setup` read the image id through
  docker-py's `container.image`, which resolves it through the image API and
  404s, so every later session start in that sandbox failed
  `workspace_setup_failed` (`runner_error`). Seen in the default Grok live
  gate, where it failed the switch and effort steps. It now reads the id the
  container recorded (`attrs["Image"]`), as the gateway check already did.
- Evidence: `tests/unit/remote/test_sandbox_workspace.py`
  (`test_runs_after_a_rebuild_removed_the_containers_image`); the default
  Grok gate passed on rerun.
- Updated [Provision sandbox workspaces](requirements/provision-sandbox-workspaces.md).

## [2026-10-26] ingest | Local services in sandbox policies

- Added the approved
  [local services amendment](../raw/product/sandbox-local-services-amendment.md)
  (product owner, 2026-10-26): coding agents in managed sandboxes reach named
  TCP services of the host stack through the gateway; joining the stack
  network and an unsandboxed host harness were rejected.
- `SandboxPolicy.local_services` (`LocalService` name, host, port) is
  implemented: the gateway answers to each name on the scope network and
  listens on its scope address only, admitting only the split, and pipes to a
  Unix socket per service; a relay in the proxy connects to the service.
  Unit tests and the Docker gate pass; a policy without services serializes
  as before.
- Added [Reach local services from sandboxes](requirements/reach-local-services-from-sandboxes.md);
  updated [Project sandbox policies](requirements/project-sandbox-policies.md),
  [Isolated harness runtimes](capabilities/isolated-harness-runtimes.md)
  and the index.

## [2026-10-26] feature | Live gates check the gateway's denials

- `TTH_GATEWAY_LOG_DENIED_PATHS=1` (off by default) makes each scope gateway
  record every denial's reason, host, method and path, never the query, in
  `denials.jsonl` in the scope's state directory; the log line keeps only the
  host. A gateway image without the `denied-paths` feature fails preparation
  with `gateway_outdated`, and a running gateway is recreated when the
  setting changes.
- Every live proxy sets it, and every provider gate ends with a
  `gateway denials` step against its `expected_denials`; a failed live test
  lists every denial in its report.
- First runs: Muse Code 1.4.13's `POST /muse-code/key` mints a Meta Model API
  key and stays denied; admitting Grok 1.0.70's `/v1/settings` turned on
  session sync and telemetry uploads, so it stays denied too.
- Review found the gateway failing open: a hook that raised before its 403
  (a non-UTF-8 path with the recording on, a target `urlsplit` cannot parse)
  let mitmproxy forward the request, and `//x/v1/messages` was checked as
  `/v1/messages`. Hooks now deny on any error (`gateway_error`), and
  `normalized_path` no longer uses `urlsplit`.
- Evidence: `tests/unit/gateway/test_gateway_http.py`,
  `tests/unit/gateway/test_sandbox_policy.py`,
  `tests/unit/remote/test_isolated_sandbox.py`,
  `tests/unit/live/test_gateway_denials.py`.
- Updated [Project sandbox policies](requirements/project-sandbox-policies.md),
  [Deployment](operations/deployment.md) and
  [Testing guidelines](operations/testing-guidelines.md); added
  [Live testing: the gateway-denial check](../raw/engineering/live-testing-gateway-denials.md).

## [2026-10-26] fix | Review of local services and denial records

- The gateway's `response` hook now denies on any error (`gateway_error`), so
  a token-exchange response the vault cannot rewrite never reaches the
  sandbox with the real tokens.
- The split's `NO_PROXY` lists the local service names, so proxy-honoring
  HTTPS and gRPC clients reach them.
- `TTH_GATEWAY_LOG_DENIED_PATHS` no longer makes a running sandbox look not
  running to reattach; the next preparation applies it. A failed denial record
  keeps the denial's reason, and the gateway keeps one handle on
  `denials.jsonl`.
- Reattaching starts the service relay only under the scope lock, without
  waiting for it. A relay restarts when its socket files were replaced, binds
  and starts without leaking sockets or a stuck thread, and stops under its
  own scope's lock only.
- A gateway that cannot listen for its services keeps serving everything
  else, and stops without waiting for open service connections. Unspecified
  and IPv4-mapped loopback hosts reach the proxy host, for MCP URLs too.
  Docker's `/etc/hosts` names (`ip6-localhost` and others) are reserved
  service names. The explicit `ip_unprivileged_port_start` sysctl and the
  gateway alias check were dropped (Docker 29.9.2 already sets the sysctl to
  0, checked in the gateway image).
- Evidence: `tests/unit/gateway/test_gateway_http.py`,
  `tests/unit/remote/test_service_relay.py`,
  `tests/unit/remote/test_isolated_sandbox.py`, `tth-types/tests/test_sandbox.py`.
- Updated [Reach local services from sandboxes](requirements/reach-local-services-from-sandboxes.md),
  [Project sandbox policies](requirements/project-sandbox-policies.md) and
  `deploy/README.md`.

## [2026-10-26] operation | Live gates run locally only

- `.github/workflows/live.yml` was removed: the live gates run locally, on a
  machine with Docker and the providers' logins, and no CI workflow runs them.
- `latest_verified` names Grok 1.0.70 and OpenCode 1.18.19.
- Evidence: `tth-grok/src/tth_grok/data/compatibility/grok.json`,
  `tth-opencode/src/tth_opencode/data/compatibility/opencode.json`,
  `SUPPORTED_HARNESSES.md`.
- Updated [Testing guidelines](operations/testing-guidelines.md); added
  [Live testing: gates run locally](../raw/engineering/live-testing-local-only.md).

## [2026-10-26] operation | Live gates check provider records; per-turn models restored on resume and close

- The per-turn model step reads each turn's model from the provider's own
  session files in the running sandbox on Codex, Grok, Muse Code and Prime
  Agent (`tests/live/native_records.py`), and the effort step the effort
  Codex, Grok and Prime Agent recorded applying; elsewhere both are pinned at
  `unverified`. The fake MCP server returns a fresh receipt the reply must
  repeat. None of this has run live yet.
- Codex, Grok, Muse and Prime Agent share `TurnModels`
  (`tth-types/src/tth_types/turn_model.py`): started and resumed sessions take
  the model they report as their baseline (a configured alias would otherwise
  fail every resumed Prime Agent turn), an empty turn model names none, an
  override on a session whose model is unknown is refused, and Grok, Muse and
  Prime Agent switch an overridden session back before closing unless a turn
  is still running. An override still in place when a runtime ends becomes
  the resumed session's baseline until the proxy carries the baseline across
  runtimes.
- The credential-free `live-infra` job moved from the removed
  `.github/workflows/live.yml` into `.github/workflows/ci.yml`, which runs it
  on every push and pull request; the provider gates stay local.
- Evidence: `tests/live/gate.py`, `tests/live/native_records.py`,
  `tests/unit/live/test_native_records.py`, `tth-types/tests/test_turn_model.py`,
  the adapters and tests of `tth-codex`, `tth-grok`, `tth-muse` and
  `tth-prime-agent`, `docs/live-testing.md`, `docs/live-test-gaps.md`,
  `docs/releasing.md`.
- Updated [Testing guidelines](operations/testing-guidelines.md) and
  [Submit turns and stream events](requirements/submit-turns-and-stream-events.md);
  added [Live testing: native evidence and the CI infrastructure job](../raw/engineering/live-testing-native-evidence.md).

## [2026-10-27] fix | Local service relays start on Python 3.13 with long state paths

- A relay bound through a directory descriptor (state paths of 100 characters
  or more) failed to start on Python 3.13 when a file had taken that
  descriptor's number: `asyncio.start_unix_server` stat'ed the socket's stale
  `/proc/self/fd/<n>/` address and raised `NotADirectoryError`, so the scope
  failed to prepare and Agentbahn's probe reported `provider_incompatible`.
  The relay now passes `cleanup_socket=False` on 3.13 and later; its stop
  already removes its own socket files.
- Evidence: `src/talktoharnesses/remote/service_relay.py`,
  `test_a_relay_serves_when_its_bind_descriptor_was_reused` in
  `tests/unit/remote/test_service_relay.py`.
- Updated [Reach local services from sandboxes](requirements/reach-local-services-from-sandboxes.md).

## [2026-10-27] operation | The proxy records each session's own model and resumes on it

- Adapters return the model a turn naming none runs on as
  `HarnessSession.session_model` (Codex, Grok, Muse, Prime Agent); the proxy
  records it on the binding (`session_model`, migration 0006), keeps it when a
  resume reports none, clears it when retention rotates the session, and
  passes it back as `ResumeSessionRequest.session_model` through the split's
  `CreateSessionRequest`. `TurnModels.opened` takes it as the resumed
  session's baseline, so an override the previous runtime ended on is undone
  by the next turn that names no model, on Codex too and after a crash or a
  forced termination. Grok and Muse no longer switch back as they close, and
  `TurnModels.restore` is gone.
- Bindings recorded before this change, and Prime Agent sessions that
  reported no model when they started, have no recorded model; their resumes
  fall back to the reported model as before.
- Evidence: `tth-types/src/tth_types/adapter.py`,
  `tth-types/src/tth_types/split_api.py`, `tth-types/src/tth_types/turn_model.py`,
  `src/talktoharnesses/domain/models.py`, `src/talktoharnesses/domain/transitions.py`,
  `src/talktoharnesses/runtime/manager.py`, `src/talktoharnesses/remote/adapter.py`,
  the adapters, services and tests of the four splits, and the proxy tests named
  on the requirement page.
- Updated [Submit turns and stream events](requirements/submit-turns-and-stream-events.md)
  and [Adapter protocol](interfaces/adapter-protocol.md).

## [2026-10-27] fix | Muse sandboxes get RTK's rules in Muse's own rules file

- The Muse live gate failed its `rtk rules` step on Muse 1.4.13: the model ran
  plain `git status`. Muse 1.4 no longer reads Codex's `~/.codex/AGENTS.md` by
  default (`context.foreign_personal_rules` is off), so the seeded rules never
  reached it. Session records from `muse exec --provider echo` show it reads
  its own `$XDG_CONFIG_HOME/muse/AGENTS.md` on 1.3.0 and 1.4.13, and Codex's
  file only with that setting on.
- The proxy now inlines RTK's Codex rules into `~/.config/muse/AGENTS.md`, and
  the muse split links that file into the private config directory it gives
  a harness with MCP servers, as it does the credential and trust files.
- Still open: Muse 1.4.13 delivers user rules once, as a reminder on the
  session's first turn, and `muse-spark-1.3` follows them only on that turn.
  Driving the split directly, the RTK prompt ran `rtk git status` 3 of 3 times
  as a session's first turn and plain `git` 3 of 3 times after the gate's
  create turn (and after a neutral one), from either rules file. The live
  gate's `rtk rules` step therefore still fails, now with the rules loaded.
- Evidence: `src/talktoharnesses/remote/sandbox_rtk.py`,
  `tth-muse/src/tth_muse/harness/config_dir.py`,
  `tests/unit/remote/test_sandbox_and_registry.py`, `tth-muse/tests/test_muse.py`.
- Updated [Isolated harness runtimes](capabilities/isolated-harness-runtimes.md).

## [2026-10-27] feature | Isolation keys keep harnesses in separate sandboxes

- `HarnessConfiguration.isolation_key` (optional, up to 64 characters of
  `[A-Za-z0-9_.:-]`, needs a sandbox policy) is part of the sandbox scope
  identity: harnesses with different keys never share a container, gateway,
  state directory or MCP routes. Unkeyed scopes keep their names.
- The proxy leaves the key out of probe and session requests, so split
  images built before it accept every configuration.
- Agentbahn's chat actions are the first consumer: an agent can read other
  sessions' MCP gateway URLs in its container, and the relay adds the stored
  credentials to any request through them.
- Evidence: `tth-types/src/tth_types/harness.py`,
  `src/talktoharnesses/remote/scoped_sandboxes.py`,
  `src/talktoharnesses/remote/adapter.py`,
  `src/talktoharnesses/django/api/schemas.py`, their tests and the Docker gate
  `test_isolation_keys_put_harnesses_in_separate_containers`.
- Added [the isolation key request](../raw/product/sandbox-isolation-keys-requirements.md);
  updated [Project sandbox policies](requirements/project-sandbox-policies.md) and
  [Probe and configure harnesses](requirements/probe-and-configure-harnesses.md).

## [2026-10-27] fix | Review fixes for session models, isolation keys and RTK rules

- `TurnModels.session_model` is the baseline only when the provider named it,
  so a configured alias is never recorded and a resume never switches to it.
  The runtime manager passes a recorded model back only while the resume's
  probe lists it (or lists no models), so a retired model no longer fails
  every turn that names none, and a reattached runtime's session carries the
  binding's recorded model.
- Prime Agent switches back before closing to a baseline it settled on after
  the session opened, which the proxy never recorded; it no longer becomes
  the baseline of the next resume.
- The proxy leaves `session_model` out of a create-session request when none
  is recorded, and `isolation_key` out of every probe and session request, at
  the split wire (`_split_wire_json`) instead of in the configuration's
  serializer, so API responses and stored snapshots carry an unset key as null.
- The API checks that an isolation key comes with a sandbox policy and shares
  the key's pattern with the domain model (`IsolationKey`,
  `require_isolation_policy`); a key without a policy returned 500 before.
- RTK seeding for grok and muse takes rtk's reference and earlier inlined
  rules back out of `~/.codex/AGENTS.md`.
- Still open: a split image newer than the proxy reports `session_model`, which
  a proxy built before the field rejects; the proxy and split images are
  upgraded together.
- Evidence: `tth-types/src/tth_types/turn_model.py`,
  `tth-types/src/tth_types/harness.py`, `src/talktoharnesses/runtime/manager.py`,
  `src/talktoharnesses/remote/adapter.py`, `src/talktoharnesses/django/api/schemas.py`,
  `src/talktoharnesses/remote/sandbox_rtk.py`,
  `tth-prime-agent/src/tth_prime_agent/harness/adapter.py`,
  `tth-muse/src/tth_muse/harness/adapter.py`, and their tests.
- Updated [Submit turns and stream events](requirements/submit-turns-and-stream-events.md),
  [Adapter protocol](interfaces/adapter-protocol.md),
  [Project sandbox policies](requirements/project-sandbox-policies.md),
  [Probe and configure harnesses](requirements/probe-and-configure-harnesses.md) and
  [Isolated harness runtimes](capabilities/isolated-harness-runtimes.md).

## [2026-10-27] fix | Second review: resumes settle the session model themselves

- Resumes switch the session back to the recorded model at once
  (`TurnModels.switch_back` in Grok, Muse and Prime Agent; Codex resumes the
  thread on it) and fall back to the reported model when the provider refuses
  it; the resume returns, and the proxy records, the model it settled on
  (`resume_session` no longer keeps the old value when none is returned). The
  runtime manager's probe-list check (`_resumable_session_model`) is gone: it
  dropped baselines the probe names differently and kept models a provider
  lists but refuses.
- Grok and Muse switch back as they close again, but only to a baseline the
  proxy did not record (`TurnModels.restore`): a session that reported no model
  when it opened kept a per-turn override across a clean close and resume.
  Muse no longer records the configured alias it switches a resumed session to.
- Muse and Prime Agent report a refused model switch as
  `provider_incompatible` (Grok already did), so only a refusal gives up the
  recorded model.
- The proxy drops every null field from split requests (`exclude_none`; a unit
  test checks every nullable request field defaults to None) instead of
  excluding new fields one by one, and resumes without `session_model` when a
  stale split image refuses it rather than failing over to a handoff. A split
  image newer than the proxy still sends `session_model`, which an older proxy
  rejects: upgrade the proxy before the split images.
- `session_model` is a required keyword of `start_session`, `resume_session`
  and `commit_session_rotation`.
- An isolation key is refused with `invalid_state` where it cannot isolate (no
  policy store, or a remote adapter on a shared endpoint). The key's
  description lives once in `tth-types` (`ISOLATION_KEY_DESCRIPTION`).
- The Docker isolation gate checks disjoint home/data volumes and state
  directories and writes under `$HOME`; it has not run yet.
- Evidence: `tth-types/src/tth_types/turn_model.py`,
  `tth-grok/src/tth_grok/harness/adapter.py`, `tth-muse/src/tth_muse/harness/adapter.py`,
  `tth-prime-agent/src/tth_prime_agent/harness/adapter.py`,
  `tth-codex/src/tth_codex/harness/adapter.py`, `src/talktoharnesses/runtime/manager.py`,
  `src/talktoharnesses/domain/transitions.py`, `src/talktoharnesses/remote/adapter.py`,
  `src/talktoharnesses/application/service.py`, and their tests.
- Updated [Submit turns and stream events](requirements/submit-turns-and-stream-events.md),
  [Adapter protocol](interfaces/adapter-protocol.md) and
  [Project sandbox policies](requirements/project-sandbox-policies.md).

## [2026-10-27] implement | Approval rules match an MCP server's tools

- A new `mcp_server` matcher (`McpServerMatcher`) matches approvals by the
  tool name harnesses give an MCP server's tools, `mcp__<server>__<tool>`;
  automatic resolution and create-and-allow pass the request's tool name to
  `matcher_matches`. Agentbahn gives the harness of a chat with its actions
  such a rule, so their calls never wait for an answer.
- Updated [Apply approval rules](requirements/apply-approval-rules.md).

## [2026-10-28] implement | A harness's sandbox status and preparation without waiting

- `POST /harnesses/{id}/sandbox/prepare` begins preparing a harness's sandbox
  and answers at once (202) with its `SandboxStatus`; `GET
  /harnesses/{id}/sandbox` follows it (`unsandboxed`, `stopped`, `preparing`,
  `ready`, or `failed` with the error). `SandboxManager.start_preparing`
  starts the shared preparation probes and turns join, and `status` reads
  this process's preparation, else the persisted, running sandbox. The
  official client has `get_harness_sandbox` and `prepare_harness_sandbox`.
- Agentbahn's chats used to probe in a background task for up to 15 minutes
  to learn when a sandbox was ready; they now ask TalkToHarnesses.
- Updated [Probe and configure harnesses](requirements/probe-and-configure-harnesses.md)
  and the [HTTP API map](maps/http-api.md).

## [2026-10-28] implement | Command-prefix and any matchers, subject scope

- A `command_prefix` matcher (`CommandPrefixMatcher`) matches a command by
  its leading words and never matches a command line with shell control
  syntax; an `any` matcher (`AnyActionMatcher`) matches every approval.
- A `subject` scope (`SubjectRuleScope`) applies to the conversations created
  with that `approval_subject`, so a client keeps rules per user of its own.
  Agentbahn uses them for "Always allow" (per person and Project) and "Auto"
  (everything in one chat).
- Updated [Apply approval rules](requirements/apply-approval-rules.md).

## [2026-10-31] update | Bump harnesses and rerun the live gates

- Claude Code moved to `claude-agent-sdk` 0.2.176 (bundled CLI 2.1.316),
  which is also its floor's SDK version; Codex to `openai-codex` and
  `openai-codex-cli-bin` 0.163.0, its exact floor; Cursor Agent to
  2026.10.22-27dcf5f; OpenCode to 1.19.5. `latest_verified` names each.
  Grok 1.0.70 and Muse Code 1.4.14-R7309.1 install unpinned and were already
  current. Prime Agent moved to 0.10.2, a native rewrite (floor 0.10.2): the
  image installs the native build and its Python kernel at build time and the
  split runs it directly; TTH seeds `~/.prime/agent/auth.json` (only the
  providers a Prime Agent sandbox may reach) instead of `~/.prime/config.json`;
  the injected `request_user_input` extension is gone, since 0.10 loads none,
  so Prime Agent asks no structured questions.
- Claude Code's steer now goes to the CLI as a queued user message, and
  `--replay-user-messages` shows when the CLI hands it over; CLI 2.1.316's
  model refused the PostToolUse hook context as a prompt injection. A steer
  left queued by an interrupt runs as a native turn the adapter drains and
  interrupts as it starts. A review of that change found, and the same change
  fixed: a second steer resent while the CLI already held it, one echo marking
  two identical steers handed, a steer resent after an interrupt, a drain that
  absorbed only one leftover native turn, an SDK `TimeoutError` taken for a
  missing steer turn (which sent an empty prompt), system messages stopping
  the steer turn's start timer, and a new turn that waited for the drain
  without rechecking a close or an interrupt. The consumer now tracks one
  phase (running, awaiting the steer's native turn, draining).
- A second review found, and this change fixed: tools of a leftover steer's
  native turn ran in yolo and under `acceptEdits`, where the CLI never calls
  `can_use_tool` (the PreToolUse hook now matches every tool and denies all
  outside a turn); SDK 0.2.176's `ConversationResetMessage` (`/clear`) failed
  as an unrecognized message (now a plain `protocol_error`); steers starting
  with `/` or holding `@path` were run or expanded by the CLI and then resent
  (now sent `client_composed`); and a steer whose send failed was still
  awaited and resent.
- The same review's other fixes: the Claude floor is CLI 2.1.316, the CLI the
  queued steer was verified on (2.1.88's model ignored a queued message); a
  submit refused while a turn runs no longer clears that turn's interrupt;
  Prime Agent cancels an extension dialog and ignores other UI requests
  instead of failing the session; and the Prime Agent image keeps its
  kernel venv and Python under `/opt/harness/prime-agent`, so scopes whose
  home volume predates the image get it, and checks the native build's
  version.
- Claude Code's steer now follows the CLI's own `command_lifecycle` reports
  (found probing CLI 2.1.316: `queued`, `started`, `completed`,
  `cancelled`, per user message under the uuid it was sent with). The
  adapter reads them from the pinned SDK's raw stream with one reader per
  session, holds a native turn's result until the turn's messages end, and
  interrupts a leftover's native turn as it starts. This replaced echo text
  matching, and with it the review's findings on slow steer turns being
  resent, messages dropped by a cancelled read, an interrupt losing the
  turn's cost, and a new turn blocked by a drain. Two bounds remain for a CLI
  that stops reporting: a 30 s deadline for a held result and a 60 s drain
  deadline. Checked against the real CLI (haiku) by driving the adapter: a
  plain turn, a steer run after the turn, one handed over after a tool
  result, and an interrupt with a steer queued, whose next turn started at
  once and stayed clean, also without `--replay-user-messages`, which the
  adapter no longer passes. No live gate was rerun.
- The vault admits Grok's new `coding_data_team` login field as metadata.
- Live: every provider gate passed except Cursor (its strict expected failure
  on usage) and Muse Code (`rtk rules`, model behaviour, two runs).
- Updated [Steer, interrupt and switch harness](requirements/steer-interrupt-and-switch-harness.md),
  [Project sandbox policies](requirements/project-sandbox-policies.md),
  [Resolve approvals and structured questions](requirements/resolve-approvals-and-structured-questions.md)
  and the [testing guidelines](operations/testing-guidelines.md).

## [2026-11-01] update | Claude Code and Prime Agent gates after the steer rewrite

- Reran both gates on images rebuilt from `d42dac6`; both pass end to end.
  Claude Code CLI 2.1.316 newly calls `api.anthropic.com/api/directory/plugins`;
  it stays denied and is listed in the gate's expected denials.
- Updated [Testing guidelines](operations/testing-guidelines.md).

## [2026-11-01] update | Companion repositories in sandbox policies

- Agentbahn Projects gained companion directories (sibling repositories such
  as generated SDKs) whose per-run linked worktrees their workflow runs edit.
  `SandboxPolicy.companion_repositories` lists those repositories; a session may
  name their linked worktrees as workspace roots, mounted writable with the
  repository's common Git directory, never the companion's own checkout.
- Updated [Project sandbox policies](requirements/project-sandbox-policies.md).

## [2026-11-01] update | Companion checkouts mounted read-only

- Agentbahn's run worktree needs `../talktoharnesses` (a path dependency) while
  talktoharnesses is a writable companion; its checkout was not mounted, so
  workspace setup failed. A policy's companion checkouts are now mounted
  read-only (binds ordered parents first, under the writable Git directory);
  they are still never writable workspaces.
- Updated [Project sandbox policies](requirements/project-sandbox-policies.md).

## [2026-11-04] repair | Correct companion identity requirements and evidence

Updated [Project sandbox policies](requirements/project-sandbox-policies.md) against
`882d8cbd38efec7b170af303f941526053dc377a` and the current working tree:
configured companions require complete recorded identities, while older policies
without companions retain empty metadata support. Distinguished recorded-identity
redirection tests from discovery-free metadata rejection and documented nested
companion worktree Git mounts. Updated the HTTP API map and wiki index.

## [2026-11-05] update | Claude turn ownership and native frame validation

- `TurnLifecycle` now owns a Claude Code turn's messages, held result,
  leftovers, pending interrupt and deadlines, and routes every native message;
  the adapter only forwards messages and publishes what the lifecycle returns.
- A drain that does not end within 60 s retires the session with
  `protocol_error` instead of starting the next turn, so late leftover output
  cannot land in it.
- Raw CLI frames are validated strictly once, at `native_frames`, into typed
  content blocks; a malformed frame or block fails the session with
  `unsupported_native_event` instead of being defaulted.
- Updated [Steer, interrupt and switch harness](requirements/steer-interrupt-and-switch-harness.md).

## [2026-11-05] update | Companion Git directories derived, not recorded

- A companion's common Git directory is no longer recorded with the policy;
  saving requires it to be `<checkout>/.git` and resolution derives it from
  the policy without asking Git. Saving also refuses a duplicate companion and
  the project's own repository.
- Mount decisions for each workspace path are one classifier, whose result does
  not depend on whether companions are configured: a nested repository under
  the project root stays a project path.
- Correction to the first 2026-11-01 entry: a companion's own checkout is
  mounted read-only (since the second 2026-11-01 entry); it is only never a
  writable workspace.
- Updated [Project sandbox policies](requirements/project-sandbox-policies.md),
  the [wiki index](index.md) and the [HTTP API map](maps/http-api.md).

## [2026-11-05] repair | Re-verify steer, sandbox policy and deployment pages

- Re-verified [Steer, interrupt and switch harness](requirements/steer-interrupt-and-switch-harness.md),
  [Project sandbox policies](requirements/project-sandbox-policies.md) and
  [Deployment](operations/deployment.md) against
  `cd81820ec18e4b0a8653d2d3353e6c0de806ed8b`, the first commit that holds every
  test, symbol and storage model they cite; their earlier stamps named commits
  without them.
- Project sandbox policies now cites `mount_plan.py` and `sandbox_paths.py`,
  which own path classification, the overlap check, bind order and the derived
  companion `<checkout>/.git`.

## [2026-11-05] update | Claude interrupt has one owner

- At `9ce489146fc00e4259c039a2fe3297b826e88c22`, `TurnLifecycle` holds a Claude
  Code turn's only interrupt flag; the normalizer keeps none, and a cancelled
  approval marks the turn interrupted through `TurnLifecycle.mark_interrupted`.
- `TurnLifecycle` publishes every event itself; the adapter no longer publishes
  what it returns. This corrects the Claude turn ownership entry above.
- Re-verified [Steer, interrupt and switch harness](requirements/steer-interrupt-and-switch-harness.md)
  against that commit, the first where its ownership sentence holds; at
  `cd81820ec18e4b0a8653d2d3353e6c0de806ed8b` the normalizer still held the
  interrupt flag.

## [2026-11-05] repair | Stop restating latest verified pins on testing guidelines

- [Testing guidelines](operations/testing-guidelines.md) named OpenCode 1.18.19
  as `latest_verified`, while `7e5e995c5b22f0348111d3ea6d7d037d3fcb428e`, its
  stamped commit, pins OpenCode 1.19.5. It now points to each split's packaged
  compatibility JSON and `SUPPORTED_HARNESSES.md` instead of restating the pins.

## [2026-11-05] feature | Harness service tiers

- A harness may name a provider service tier (`service_tier`); capabilities
  advertise each model's tiers beside its efforts. Codex lists `priority`
  (Fast) and starts and resumes threads on the named tier, so Agentbahn's
  agent configurations can offer it. The proxy checks the tier against the
  model's advertised tiers for every kind.
- Added the [service tier requirements](../raw/product/harness-service-tiers-requirements.md)
  source and updated
  [Probe and configure harnesses](requirements/probe-and-configure-harnesses.md),
  [Harness instance](domain/harness-instance.md) and
  [Conversation](domain/conversation.md).

## [2026-11-05] review | Service tier review fixes on master

Against baseline `1de4fd6` plus the service tier feature and this working tree:

- Service tiers: the tier check moved into the remote adapter's probe, which
  every harness probe and launch passes through; an empty tier is stored as
  none; Codex skips a tier without an id, advertises a model's non-standard
  catalog default (`default_service_tier`) with the standard tier `default`
  beside it, refuses a per-turn model without the thread's tier before the
  turn, and resumes on the configured model when the recorded one lacks it.
- Claude Code: a close while an interrupt is in flight answers the interrupt
  instead of cancelling its caller; a CLI that reports no lifecycle holds the
  next turn at most 5 s for leftovers instead of retiring the session; an SDK
  without its private stream is `provider_incompatible`.
- Updated [Probe and configure harnesses](requirements/probe-and-configure-harnesses.md)
  and [Steer, interrupt and switch harness](requirements/steer-interrupt-and-switch-harness.md).

## [2026-11-06] fix | Sessions may write their companion worktrees under a policy

- Agentbahn run 14's Codex session could not write the run's companion
  worktrees: the proxy mounted them writable, but Codex's workspace-write
  profile granted writes only to the working directory and its Git
  directories. The proxy now sends Codex and Claude Code policy sessions a
  `WorkspaceGrant` derived from the scope's mount plan: their writable
  workspace roots and, for Codex, the Git directories of those roots'
  checkouts that the plan binds writable. Codex adds exactly that to its
  profile. A first version had the Codex split ask Git
  about each root; a code review reproduced how a session could rewrite a
  worktree's `commondir` so that the next session was granted another
  repository's Git directory, and found its test passing without the fix
  because it ran under `/tmp`.
- Claude Code gets the grant's writable roots, without the working directory,
  as additional directories, so outside yolo it no longer asks before each
  edit in a companion worktree; without a policy it gets none.
- A scoped-sandbox test covers a workspace of side-by-side worktrees: each is
  bound at its own path and granted with its repository's Git directories.
- A second review found the first grant too narrow and the companion
  protection too shallow. The grant is now derived from the mount plan alone:
  every Git directory the plan binds writable counts, so a project root of
  several repositories, a repository created after the policy and a
  submodule commit again. The scope binds a companion's `hooks`, `config`,
  `config.worktree`, `modules`, `HEAD`, `index` and `worktrees` read-only
  inside its writable Git directory, with the session's own worktree's Git
  directory writable, for every kind; the grant's read-only entries are gone.
  A Codex split image that predates grants is refused under a policy instead
  of falling back to Git discovery. Only Codex and Claude Code are sent a
  grant, Git is asked only for Codex's, and a Git lookup that fails is a
  `sandbox_unavailable` error on the proxy and fails the session start in the
  Codex split, as before.
- Updated [Provider adapters](architecture/provider-adapters.md),
  [Project sandbox policies](requirements/project-sandbox-policies.md) and
  [Adapter protocol](interfaces/adapter-protocol.md).

## [2026-11-06] fix | The Prime Agent image build accepts the version its native build reports

- Since `7e5e995` the Prime Agent image build compared the native build's
  `--version` output with `prime-agent <pin>`, but the 0.10.2 native build
  prints the bare version, so every build failed at that step without saying
  why. The `/opt` layout evidence in
  [Testing guidelines](operations/testing-guidelines.md) predates that check.
- The build now reads the version as the split's probe does: stdout, else
  stderr, with an optional `prime-agent ` and `v` prefix, and still requires
  exactly the pin (`0.10.20` and `0.10.2-rc1` fail). A mismatch fails the
  build naming the reported version and the pin. Checked against the native
  binary in the built `tth-prime-agent` image: the 0.10.2 pin is accepted and
  a 0.10.3 pin fails with that message.

## [2026-11-06] fix | Policy saves work again on databases that applied migration 0007

- `dab1de9` added migration `0007_policy_companion_directories`, a NOT NULL
  `companion_directories` column on policy revisions. `cd81820` derived
  companion Git directories as `<checkout>/.git` instead and deleted the
  migration file rather than reversing it, so a database that had applied
  0007 kept the column while the model stopped writing it. Every policy save
  there failed with `NOT NULL constraint failed:
  talktoharnesses_sandbox_policy_revision.companion_directories`, which
  Agentbahn reported as a 502 on saving a Project's sandbox settings.
- 0007 is restored unchanged and `0008_remove_policy_companion_directories`
  drops the column, so databases that applied 0007 and new ones reach the
  same schema; existing revisions keep their rules and repository directory.
  `tests/unit/django/test_policy_companion_directories_migration.py`
  reproduces the failed save at the 0007 schema and saves a policy after
  0008. [Project sandbox policies](requirements/project-sandbox-policies.md)
  is unchanged: what a revision stores is the same.
- `makemigrations --check` passed when `cd81820` deleted the migration with
  its field, so `tests/test_migration_drift.py` now pins every committed
  migration: deleting or renaming one fails, and a new migration is appended
  to the list. The packaging tests check every migration ships in the wheel
  and sdist, not only `0001`.

## [2026-11-07] update | Workspace roots get their setup too

- Ingested the [workspace root provisioning amendment](../raw/product/workspace-root-provisioning-amendment.md):
  before a session opens, TTH now runs `.tth/setup.sh` in each workspace root
  after the working directory, so a companion repository's worktree has its
  environment in the sandbox. Agentbahn run 70 had failed to commit in an
  Agentbahn companion worktree whose pre-commit hook runs `uv run`.
- `runtime/workspace_setup.py` sets up the working directory and then each
  root once, in order, with a recorder per run; the adapter hook takes the
  directory to set up. The first failure fails the session and skips the
  roots after it. [Provision sandbox workspaces](requirements/provision-sandbox-workspaces.md)
  and `deploy/README.md` describe it; `tests/runtime/test_workspace_setup.py`
  and `tests/unit/remote/test_remote_adapter.py` cover it.
- Review follow-up: a root the policy binds read-only is skipped, since its
  setup could not write there (`IsolatedSandbox._setup_writable`), and
  `SandboxManager.prepare_workspace` resolves each directory before its lock
  and stamp, so two spellings of one directory no longer run concurrently.
  `tests/unit/remote/test_isolated_sandbox.py` and
  `tests/unit/remote/test_sandbox_and_registry.py` cover both.

## [2026-11-07] update | A conversation can move to its policy's latest revision

- Ingested the [conversation sandbox policy refresh amendment](../raw/product/conversation-policy-refresh-amendment.md):
  `POST /conversations/{id}/sandbox-policy/refresh` accepts a switch to the
  binding's own configuration on its sandbox policy's latest revision, or
  answers 204 when the binding already runs it. Agentbahn calls it before a
  resumed step's turn, so a Project policy fix reaches a resumed run.
- `TalkToHarnessesService.refresh_sandbox_policy` shares `_accept_switch` with
  `switch_harness`; the client's `_command` now takes the accepted statuses.
  [Steer, interrupt, and switch harness](requirements/steer-interrupt-and-switch-harness.md),
  [Project sandbox policies](requirements/project-sandbox-policies.md) and the
  [HTTP API map](maps/http-api.md) describe it.

## [2026-11-07] update | Workspace setup spells directories as the sandbox mounts them

- Review fix: `SandboxManager.prepare_workspace` resolved a directory to its
  real path, which a mount root that is itself a symbolic link (`~/dev` on
  another drive) does not bind, so every non-policy session failed with
  `sandbox_path_not_mounted`, even with `TTH_WORKSPACE_SETUP=0`. It now keeps
  the mount root's bound spelling, resolves strictly (a missing directory or a
  link loop is refused as not mounted), and checks the kill switch first.
- The skipping of read-only roots and the single setup per spelling were moved
  out of the acceptance criteria of
  [Provision sandbox workspaces](requirements/provision-sandbox-workspaces.md):
  the amendment does not approve them, so they await approval.

## [2026-11-07] update | Nothing is accepted while a switch is in flight

- Review fix: accepting a harness switch or a sandbox policy refresh checked only
  `conversation_busy`, so a second one could be accepted before the first ran
  and undo or repeat it, and `submit_turn` accepted a turn the worker could run
  on the outgoing binding, the egress failure the refresh exists to fix. Both
  accept paths (`TalkToHarnessesService._require_switchable`) and the domain
  `submit_turn` now refuse with `conversation_busy` while `switch_in_flight`;
  an Idempotency-Key replay still returns the accepted command.
- A refresh replay compared the stored payload with the conversation's current
  binding, so a retry after a later switch conflicted and a switch's key could
  replay as a refresh. `SwitchHarnessPayload.sandbox_policy_refresh` marks the
  request kind, and each entry point replays only its own kind.
- [Steer, interrupt, and switch harness](requirements/steer-interrupt-and-switch-harness.md)
  and `docs/http-client.md` describe it; `tests/unit/application/test_switch_harness.py`
  covers it. Acceptance criteria are unchanged.

## [2026-11-07] update | Review follow-ups for switches and workspace roots

- Steering an idle conversation queues a new turn, so `apply_steer` now refuses
  it with `conversation_busy` while a switch is in flight, as `submit_turn`
  does (both through `_refuse_prompt_during_switch`).
- `CommandProcessor._fail_switch` retries its commit over an optimistic
  conflict, so a failed switch is settled instead of staying in flight and
  refusing every turn until the worker restarts.
- A sandbox policy refresh with nothing to adopt answers 204 before checking
  that the conversation is idle and the worker ready, so resuming a busy
  conversation does not fail. Switch and refresh replays share
  `TalkToHarnessesService._replay_switch`.
- `SwitchHarnessPayload` writes `sandbox_policy_refresh` only when it is true,
  so plain switch rows stay readable by earlier builds during a rollback.
- Workspace setup no longer refuses a missing directory inside a mount root (it
  was refused as not mounted since earlier on this date): such a directory, or one without
  `.tth/setup.sh`, is reported `absent` from the proxy host without a
  `docker exec`. Setup events name each directory as configured, not as the
  sandbox binds it. [Provision sandbox workspaces](requirements/provision-sandbox-workspaces.md),
  [Steer, interrupt, and switch harness](requirements/steer-interrupt-and-switch-harness.md)
  and `docs/http-client.md` describe it; `tests/unit/application/test_switch_harness.py`,
  `tests/runtime/test_workspace_setup.py` and
  `tests/unit/remote/test_sandbox_and_registry.py` cover it.

## [2026-11-05] fix | An answer the gateway failed to forward is sent again

- Agentbahn run 37 (Strict Code Review) hung in its validation step: the
  proxy auto-approved a Claude Code `grep`, and the scope's gateway answered
  the delivery with a 502 that never reached the split. The proxy marked the
  answer command's outcome unknown and kept the interaction resolved, so the
  CLI waited for good and the turn never ended.
- The proxy sends an answer again after a connection error or a gateway 502,
  503 or 504, five times over about eight seconds, and takes the split's
  `invalid_state` refusal after such an attempt as delivered.
- An answer that still cannot be delivered ends its turn as `outcome_unknown`.
- Updated [Resolve Approvals and Structured Questions](requirements/resolve-approvals-and-structured-questions.md).

## [2026-11-06] maintenance | Correct answer-failure ownership and test evidence

- At baseline `9c333bfeffad0c3060968d87a2ac0eb20a207abc`, corrected
  [Resolve Approvals and Structured Questions](requirements/resolve-approvals-and-structured-questions.md)
  to name `_fail_answer_delivery` and the cancellation, unrelated-turn and
  post-delivery checkpoint regressions.
- Answer failure now shares its pure command transition and the turn-failure
  commit/publish/wake path; interaction tests share their existing setup.

## [2026-11-07] correction | Answer retry timing and uncertain delivery

Corrected [Resolve Approvals and Structured Questions](requirements/resolve-approvals-and-structured-questions.md)
against `618aa28dfe2f6bae8b916ff949a1a92ede06ac52` plus the working tree:
transport failures include timeouts, and the five retry delays (0.2, 0.5, 1, 2 and
4 seconds) are in addition to request time. Only the interaction's still-active
turn ends, excluding invalid_state refusals and cancellations. The public failure
message now preserves delivery uncertainty. The shared outcome-unknown writer
retries only the state commit before publishing once and waking queued work;
wake conflicts retry independently. The dated November 5 entry is historical.

## [2026-11-08] ingest | Codex yolo runs with full access

- Added [Codex yolo full access amendment](../raw/product/codex-yolo-full-access-amendment.md),
  approved by the user after Agentbahn run 84, whose yolo Codex step could not
  write uv's cache under workspace write.
- Updated [Probe and Configure Harnesses](requirements/probe-and-configure-harnesses.md)
  against `004358fdcff6d0c82b05bd49506bb8e8e79f9620` plus the working tree:
  `canonical_codex_mode` selects `full_access` for a yolo harness without a
  mode; a configured mode still decides.

## [2026-11-08] ingest | Codex workspace write grants toolchain caches

- Updated [Provider Adapters](architecture/provider-adapters.md) against
  `004358fdcff6d0c82b05bd49506bb8e8e79f9620` plus the working tree: the Codex
  workspace-write profile grants the toolchain cache directories
  `TOOLCHAIN_ENV` points at `/data`, so `uv run` and `npm install` work in a
  workspace-write session; the rest of `/data` stays read-only.
- Added [Codex yolo full access withdrawal](../raw/product/codex-yolo-full-access-withdrawal.md):
  the user withdrew the amendment recorded in the entry above before release.
  `canonical_codex_mode`, the Codex adapter and their tests are back to the
  committed behaviour, a yolo Codex harness without a mode runs with workspace
  write, and [Probe and Configure Harnesses](requirements/probe-and-configure-harnesses.md)
  is back to its committed text.

## [2026-11-08] repair | Align answer delivery requirements with outcome replay

- Corrected [Resolve approvals and structured questions](requirements/resolve-approvals-and-structured-questions.md)
  against baseline `02ae68c43ab0ae65745b953f794f966db7ba0a83` plus this working
  tree: identical answers share the original success or failure, changed
  duplicates are rejected, and `invalid_state` remains a failure after transport
  uncertainty. Intent and acceptance criteria are unchanged.
- Added all seven split replay suites and remote refusal tests as evidence,
  updated the answer-delivery test location, and recorded atomic terminal
  settlement and queued-submit release after runtime retirement.
- Updated the product map and wiki index to surface the replay contract.

## [2026-11-08] maintenance | Test evidence after the redundant-test prune

Against `7a3ee5e` plus the working tree, repointed test evidence at the merged,
parametrized tests that replaced removed or renamed ones in
[Apply Approval Rules](requirements/apply-approval-rules.md),
[Probe and Configure Harnesses](requirements/probe-and-configure-harnesses.md),
[Project Sandbox Policies](requirements/project-sandbox-policies.md),
[Resolve Approvals and Structured Questions](requirements/resolve-approvals-and-structured-questions.md),
[Retain and Prune Transcripts](requirements/retain-and-prune-transcripts.md),
[Steer, Interrupt, and Switch Harness](requirements/steer-interrupt-and-switch-harness.md)
and [Host Django ASGI with Readiness](requirements/host-django-asgi-with-readiness.md).
Corrected two older citations the new check found: the live token-usage tests in
[Report Harness Token Usage](requirements/report-harness-token-usage.md) are the
`*_sandbox_live.py` files, and the retired-model resume test in
[Submit Turns and Stream Events](requirements/submit-turns-and-stream-events.md) is
`test_resume_records_the_session_model_the_adapter_settled_on`.
`wiki_lint` now refuses a backticked `test_*` name that names no test in the
repository.
Restored Django coverage of the unfenced rotation commits retention makes (`test_unfenced_session_rotation_updates_the_active_binding_row`), now cited from
[Retain and Prune Transcripts](requirements/retain-and-prune-transcripts.md) and
[Submit Turns and Stream Events](requirements/submit-turns-and-stream-events.md).
Merged with the answer-delivery repair above: the remote adapter's retry table
follows its rule that `invalid_state` after an uncertain attempt stays a failure,
and the command-processor answer tests keep their names in
`tests/unit/application/test_command_processor_answers.py`.

## [2026-11-01] ingest | Antigravity harness kind

- Source: [Antigravity harness support](../raw/product/antigravity-harness-support.md),
  approved 2026-10-31: drive `agy acp` (agy's ACP stdio server) rather than
  headless print mode or the `google-antigravity` SDK, authenticate with the
  host's agy Google login vaulted through the gateway (`GEMINI_API_KEY` as the
  fallback), and deliver the split with a live gate.
- New split `tth-antigravity` (port 8118), templated on Cursor's ACP split:
  `model`/`thought_level` configuration options, `session/request_permission`
  approvals, `elicitation/create` questions, `session/cancel`, `session/load`,
  usage from the prompt response; no steer, no modes. Recorded agy 1.4.12
  frames are its test fixtures.
- Proxy: `HarnessKind.ANTIGRAVITY`, port, auth file, `GEMINI_API_KEY`
  passthrough, RTK rules in `~/.gemini/GEMINI.md`, a `google` gateway provider
  (Code Assist methods, userinfo, token refresh, Gemini API), and vault support
  for agy's login file and Google's refresh.
- Live: the Antigravity gate passed end to end; `latest_verified` is `agy-1.4.12`.
- Updated [Unified harness adapters](capabilities/unified-harness-adapters.md),
  [Compatibility and adapters](maps/compatibility-and-adapters.md),
  [Product overview](maps/product-overview.md),
  [Provider adapters](architecture/provider-adapters.md),
  [Technology stack](architecture/technology-stack.md),
  [System context](architecture/system-context.md),
  [Deployment](operations/deployment.md),
  [Isolated harness runtimes](capabilities/isolated-harness-runtimes.md),
  [Probe and configure harnesses](requirements/probe-and-configure-harnesses.md),
  [Resolve approvals and structured questions](requirements/resolve-approvals-and-structured-questions.md),
  [Report harness token usage](requirements/report-harness-token-usage.md),
  [Steer, interrupt and switch harness](requirements/steer-interrupt-and-switch-harness.md),
  [Submit turns and stream events](requirements/submit-turns-and-stream-events.md),
  [Project sandbox policies](requirements/project-sandbox-policies.md),
  the [testing guidelines](operations/testing-guidelines.md) and the index.

## [2026-11-01] update | Antigravity review fixes

- Gateway images carry a `kind-<kind>` feature for each kind added since the
  feature label; a policy listing Antigravity needs `kind-antigravity`, so an
  older gateway fails `gateway_outdated` instead of refusing the policy.
- The `tth-antigravity` image installs a pinned agy release archive checked
  against its SHA-512 instead of the install script's latest release.
- agy's public `client_secret` passes through Google refreshes only.
- The split redacts tool output across updates, in completed tails and in
  failure messages (tail-limited, structured errors by their message), takes a
  replaced tool output's overlap so trimmed output is not repeated, gives a
  partial approval input the command the tool call reported, answers
  free-text-only questions, shares one thinking-level lookup between probe and
  adapter, and deletes each probe session's conversation file.
- The live gate reads agy's model names by their protobuf length.
- Updated [Deployment](operations/deployment.md),
  [Project sandbox policies](requirements/project-sandbox-policies.md) and
  [Resolve approvals and structured questions](requirements/resolve-approvals-and-structured-questions.md).

## [2026-11-01] fix | Code review of the Antigravity changes

- The gateway's configuration leaves out `providers`, which it never reads, so
  older gateway images keep serving a policy that lists Antigravity; only an
  Antigravity sandbox needs the `kind-antigravity` feature.
- The Antigravity ACP normalizer reports a token count of 0 instead of dropping
  it. Only Google refreshes rewrite an RFC 3339 `expiry`.
- Updated [Deployment](operations/deployment.md),
  [Project sandbox policies](requirements/project-sandbox-policies.md) and
  [Report harness token usage](requirements/report-harness-token-usage.md).

## [2026-11-09] maintain | Correct Antigravity capability and gateway documentation

- Corrected the split Dockerfile wording in [Deployment](operations/deployment.md)
  and the compatibility aggregation wording in
  [Floor-and-probe compatibility](capabilities/floor-and-probe-compatibility.md)
  to avoid fixed counts.
- Corrected OpenCode MCP support in
  [Unified harness adapters](capabilities/unified-harness-adapters.md) and
  included Antigravity in the RTK rules cleanup described by
  [Isolated harness runtimes](capabilities/isolated-harness-runtimes.md).
  Usage-provider counts and historical live-gate statements remain unchanged.
- Consolidated the Google gateway route description in
  [Project sandbox policies](requirements/project-sandbox-policies.md),
  covering every admitted route family from
  `src/talktoharnesses/gateway/routes.py`; Deployment now points there.
- Checked against repository baseline
  `a1a6257366139aabf2ed323b3a19d7e5dfe16af6`.

## [2026-11-09] fix | Claude Code offers the account's newer models

- Sandboxed Claude probes advertised only the CLI's built-in aliases, so
  Fable 5.2 (`claude-fable-5-2`) could not be chosen. The probe now appends
  the Models API models the CLI does not name. A sandboxed probe listed
  `claude-fable-5-2`, and a sandboxed turn on it completed and reported that
  model. The sandbox policy is unchanged.
- Updated [Probe and configure harnesses](requirements/probe-and-configure-harnesses.md).

## [2026-11-09] maintain | Serialize workspace setup across harness kinds

- [Provision Sandbox Workspaces](requirements/provision-sandbox-workspaces.md),
  inspected against `cceed02092fdad55b3a89827455cb7b62c9ae6a6` plus the working
  tree: `workspace_runner` now also takes a `flock` on the working directory,
  which every kind's sandbox shares through the bind mount, so two kinds no
  longer run one directory's `.tth/setup.sh` at the same time (Agentbahn's
  `npm ci` emptied `node_modules` under another kind's install). A filesystem
  that cannot lock a directory runs without it. The Gap section no longer lists
  the unserialized cross-kind setups; the lock awaits approval as an
  implementation choice. `deploy/README.md` describes it.

## [2026-11-10] fix | Claude Code lists the account's models from its own catalog

- Replaced the Models API merge of 2026-11-09 after its review: the gateway
  now admits Claude Code's feature flags (`POST /api/eval`) and its
  organization's model catalog (`GET /api/organizations/*/model_selector/cc`,
  a provider route with a one-segment `*`), and the probe reports the CLI's
  list alone. The first probe of a split process runs two sessions kept open
  for 2 s first, which a CLI in a new home needs to read its account and flags.
- A fresh sandbox's first probe listed 14 models, `claude-fable-5-2` among
  them, and the Claude Code live gate passed on those images.
- Changed the Claude Code acceptance criterion in
  [Probe and configure harnesses](requirements/probe-and-configure-harnesses.md)
  to match; it and its predecessor of 2026-11-09 await human approval.
- Updated [Project sandbox policies](requirements/project-sandbox-policies.md)
  and [Testing guidelines](operations/testing-guidelines.md).
- Checked against repository baseline
  `acd10b46601b65920f854f6f127e9c25756b1c0b`, with the change uncommitted.

## [2026-11-10] fix | Review fixes to Claude Code's model catalog routes and probe

- After a review of the change above: the feature-flag and model-catalog routes
  are Claude Code's alone (`ProviderRoute.kinds`), no longer every harness
  kind's that holds an Anthropic credential (OpenCode, Prime Agent); a provider
  route's `*` segment is one identifier of letters, digits, `-` and `_`, and
  such a route admits nothing under it.
- The probe's two kept-open sessions run one probe at a time (probes that
  arrive together wait for the first one's), and again on the next probe, up to
  three times per process, while no list names a catalog model. An API key
  skips them and lists the Models API's models after the CLI's, as on
  2026-11-09; a login whose flags leave the catalog off still lists the CLI's
  built-in models alone.
- Unit tests only; the Claude Code live gate was not rerun on these fixes.
- Updated [Probe and configure harnesses](requirements/probe-and-configure-harnesses.md)
  and [Project sandbox policies](requirements/project-sandbox-policies.md). The
  Claude Code acceptance criterion is unchanged and still awaits human
  approval; it does not cover the API key's list.
- Checked against repository baseline
  `acd10b46601b65920f854f6f127e9c25756b1c0b`, with the change uncommitted.

## [2026-11-10] maintain | Expose degraded workspace directory locking

- The workspace runner reports `directory_lock: false` on start and skip
  phases when the filesystem cannot lock the working directory; normal
  locked phases remain unchanged. EINVAL is treated as a runner error.
- Updated deployment guidance and workspace provisioning evidence for the
  unsupported-directory-lock path and its matching-stamp skip.

## [2026-11-10] maintain | Expose degraded workspace locking in proxy logs

- [Provision Sandbox Workspaces](requirements/provision-sandbox-workspaces.md)
  now names the proxy warning emitted for a runner phase with directory locking
  disabled, including its container and working directory.

## [2026-11-11] fix | A failed turn names the provider's reason

- A request the provider refused (a 404 `model_not_found`, say) ends in a
  Claude Code CLI result that is an error, lists no errors and words the
  reason as its text. The Claude Code normalizer reported such a turn as
  `turn_failed` with only `claude turn failed`; it now reports the listed
  errors, else the result's text, else `claude turn failed` with a
  non-`success` subtype after it. Blank errors and blank text name no reason.
- The result also names the HTTP status the provider answered with
  (`api_error_status`, which the frame parser dropped before; a value that
  is not a number names none).
- Every split names a provider's failure through one function,
  `provider_failure_code` in `tth-types/src/tth_types/turn_failures.py`,
  which also holds the codes. A status decides first: 529 is
  `provider_overloaded`, a 404 whose reason names a model is
  `model_unavailable`, and any other status below 500 keeps the split's code
  whatever the words. Otherwise a reason that words an overloaded provider
  is `provider_overloaded`: an error identifier (`overloaded_error`), a bare
  "Overloaded", "529 Overloaded", or a sentence about the service (Codex's
  "Selected model is at capacity. Please try a different model."). Every
  other failure keeps the split's code: `provider_error`, or `prompt_error`
  on Grok, Cursor and Antigravity.
- Each split passes what its harness reports in a structured form: Claude
  Code the result's status (also from the SDK's `ResultError` when the
  stream fails), Codex the turn's `codexErrorInfo` and the SDK's
  `is_retryable_error`, OpenCode an `APIError`'s `statusCode` and
  `responseBody`, the ACP splits the `data` of the agent's JSON-RPC error,
  Muse the error object. The text of an exception a split raised itself is
  not read for a code.
- Every split now redacts a failed turn's message with the session's
  patterns, and Codex its provider warnings.
- Agentbahn retries a turn whose model is reported unavailable after it
  answered, and a turn whose provider is overloaded, and recognises each by
  its code alone, imported from `tth_types`. Its run 117 failed on the
  generic message.
- Unit tests only; no live gate was rerun. OpenCode's `APIError` fields were
  read from the installed CLI's bundle; no ACP agent's overload error was
  recorded, so the shape of its `data` is not confirmed.
- Updated [Submit Turns and Stream Events](requirements/submit-turns-and-stream-events.md).
- Checked against repository baseline
  `15bdce2f312b532a5b3e67f9746b88fc4786b8f0`, with the change uncommitted.

## [2026-11-11] fix | Claude Code logins with MCP server logins, and tracebacks without values

- Claude Code 2.1.322 writes `mcpOAuth` into `~/.claude/.credentials.json`:
  the host's MCP server logins and their OAuth discovery state. The vault
  refused the whole login on its fields (`serverName` first), so every Claude
  Code sandbox start failed `credential_proxy_unsupported` (Agentbahn runs
  119, 120 and 123). The vault now seeds a Claude Code sandbox with the
  `claudeAiOauth` entry alone; a refresh keeps the host's other entries, as
  the host last wrote them when it rewrote the file during the refresh.
- A login file without the kind's login (Claude Code, Prime Agent) is a
  missing login: the start fails `credential_missing` instead of
  `credential_proxy_unsupported`, and a Claude Code sandbox with an
  `ANTHROPIC_API_KEY` starts on the key with no login file seeded.
- A snapshot that fails keeps the handles of the last good read, so a token
  refresh in flight still persists its rotated tokens.
- A Claude Code sandbox on a login file needs a gateway image with the new
  `claude-login-entry` feature and fails `gateway_outdated` on an older one,
  instead of a provider error on every turn.
- The failure's traceback logged the start of the host's Claude access token:
  loguru's default `diagnose=True` prints the values of the variables on each
  traceback line. The host's three loguru sinks (stderr, the log file, the
  log exporter) now pass `diagnose=False`. The two lines in the host's
  `talktoharnesses.log` were masked in place; the token itself is only
  retired by signing in again on the host.
- The credential-free echo gates seeded a flat Claude login the vault no
  longer admits; `tests/live/external_proxy.py` now seeds a `claudeAiOauth`
  entry.
- Unit tests only; no live gate was rerun. The scope gateway image has to be
  rebuilt for the vault change (`deploy/build-splits.sh`), and the proxy
  restarted for both.
- Updated [Project sandbox policies](requirements/project-sandbox-policies.md),
  [Deployment](operations/deployment.md) and
  [Observability](architecture/observability.md).
- Checked against repository baseline
  `695e9f02909b58bdcb213a7f98235a246eb263ec`, with the change uncommitted.

## [2026-11-12] fix | Claude Code turns survive an idle wait

- A Claude Code turn that sat idle for about seven minutes or more (a person
  answering a question, a long command) failed on its next request with
  "There's an issue with the selected model (...)": the CLI sent the request
  as the continuation of a provider-held thread, which the provider answered
  404. Five of five such waits since 2026-11-10 failed.
- Every session's CLI now runs with `CLAUDE_CODE_TETHER_LIVE=0`
  (`tth-claude/src/tth_claude/harness/adapter.py`, `_CLI_ENVIRONMENT`), so it
  sends whole requests as before the feature flag reached it.
- Checked with the bundled CLI (2.1.316) in one sandbox, two runs side by
  side around a 450 s command: the run as it was failed with the 404, the run
  with the variable set completed. Unit tests; no live gate was rerun. The
  Claude sandbox image has to be rebuilt for the change.
- Updated [Submit Turns and Stream Events](requirements/submit-turns-and-stream-events.md).

## [2026-11-12] fix | A proxy restart keeps the turns in flight

- On 2026-11-12 a development stack was restarted with five turns in flight,
  each waiting on an approval, and all five were lost. The proxy's shutdown
  interrupted them and deleted their split sessions (`session_closed`, reason
  `shutdown`, on each conversation), without settling the turns. The restarted
  proxy's first reattach found its session gone; its fallback probed the
  sandbox, which built an image for two minutes and replaced the container a
  rebuilt image had outdated, and the other reattaches waited behind it.
- Shutdown now detaches from a turn recovery would reattach to: no interrupt,
  no close, nothing committed. Recovery reattaches every claimed conversation
  before it prepares any sandbox, a batch at once. A reattach takes the
  sandbox as it is, whatever its record's state, and asks again for up to
  15.5 seconds while the split still counts the previous stream as attached
  or cannot be reached; it also starts the scope's MCP relay again. A
  preparation that finds a sandbox's container or running gateway outdated
  while the split holds sessions (asked with the image's health command in
  the container) changes nothing and fails with the retryable
  `sandbox_preparing`, reason `replacement_deferred`; a session start that is
  deferred closes the proxy's idle runtimes in that sandbox. A recovery probe
  that fails with `sandbox_preparing` reads the binding's recorded launch
  instead of assuming the harness cannot resume.
- Recorded as [ADR 0009](../raw/engineering/adr-0009-proxy-restart-keeps-turns.md),
  which replaces ADR 0008's consequence that a graceful shutdown closes
  sessions; the requester asked for this behaviour, and the ADR awaits the
  usual human confirmation. The detach grace stays 120 seconds.
- Updated [Split session reattach decision](decisions/split-session-reattach.md),
  [Split services decision](decisions/split-services.md),
  [Sandbox toolchain hygiene](decisions/sandbox-toolchain-hygiene.md),
  [Runtime isolation architecture](architecture/runtime-isolation.md),
  [Adapter protocol](interfaces/adapter-protocol.md),
  [Customize sandbox images](requirements/customize-sandbox-images.md),
  [Project sandbox policies](requirements/project-sandbox-policies.md),
  [Deployment](operations/deployment.md) and
  [Testing guidelines](operations/testing-guidelines.md).
- No HTTP API or event shape changed; `session_closed` gains the reason
  `sandbox_outdated`. No split code changed, so no image has to be rebuilt;
  the proxy has to be restarted, and the restart that installs this still
  runs the old shutdown.
- The non-live suite passes. The restart gate
  (`tests/live/external/test_proxy_restart_reattach.py`) passed twice with its
  new graceful-stop case, and the sandbox gateway gates
  (`tests/live/test_sandbox_docker.py`) passed, on images built from the
  working tree under a private tag. No provider gate was rerun, and no gate
  holds a replacement back with a turn in flight.
- Checked against repository baseline
  `eafb5f62c3c725cc34117b19ca463cf004c4a87b`, with the change uncommitted.

## [2026-11-12] fix | A lost lease, a dropped stream and an early stop keep the turn

- Three cases the restart change above still lost a running turn in.
- A session's start and its resume now commit the cursor of the split
  session they opened, at frame 0, with `session_started` or
  `session_resumed`. Before, a turn had no cursor naming its session until
  the session's first event batch, so a stop before that closed it.
- A worker that loses its lease (a host that slept), a conversation's lease,
  or a write to a stale owner now lets go of a turn that continues on its
  split instead of closing its session, writing nothing: fences go first, a
  pending event batch is dropped, and the pump settles nothing. Taking the
  worker lease back expires the conversation leases still held under the
  worker's id, and the takeover recovery reattaches. Cleaning up a lost
  fence from inside an event batch's delayed flush could wait on itself
  forever; the batch is now dropped without waiting.
- An event stream that ends without the split's end frame is reopened after
  the last frame read, asking again for up to 15.5 seconds; the turn is
  settled only when the split ended the session, no longer has it, or the
  attempts are spent.
- Still lost: a turn on a session installed by a harness switch, a retention
  rotation or a recovery handoff that a stop catches before the session's
  first event batch; and any turn whose split loses the session (the sandbox
  container or split process restarts, or the proxy stays away longer than
  the detach grace).
- Extended ADR 0009 and updated
  [Split session reattach decision](decisions/split-session-reattach.md),
  [Split services decision](decisions/split-services.md),
  [Runtime isolation architecture](architecture/runtime-isolation.md),
  [Adapter protocol](interfaces/adapter-protocol.md) and
  [Testing guidelines](operations/testing-guidelines.md).
- No HTTP API or event shape changed, and no split code.
- The non-live suite passes. The restart gate, now with a gateway restart
  and a proxy frozen past its leases, and the proxy smoke gate passed on
  images built from the working tree under a private tag; the restart gate
  twice.
- Checked against repository baseline
  `eafb5f62c3c725cc34117b19ca463cf004c4a87b`, with the change uncommitted.

## [2026-11-13] fix | Review fixes for the restart that keeps its turns

- A strict review of the uncommitted change above found that a reattach
  interrupted by a second shutdown or a lost lease deleted the split session
  it was reattaching to, as every failed reattach did. `RuntimeManager` now
  detaches from the session when a reattach is cancelled or refused as a stale
  owner's, and returns None for one it gives up, after closing the session
  and clearing the committed cursor. Recovery decides again from the store,
  so the cursor of a failed reattach is no longer blanked in memory in three
  places, and `_recover_owned` lost its `reattach` flag and three-state
  result.
- A native resume or a handoff that recovery starts in a sandbox that is not
  ready no longer reads `sandbox_preparing` as the harness rejecting the
  session (`provider_incompatible`, then `requires_session_recreation`): the
  conversation waits, owned, and the recovery each heartbeat starts tries
  again. A sandbox waits for its replacement as long as a turn runs in it.
- A preparation that defers a sandbox's replacement serves the scope's MCP
  routes and local services before it ends; a reattach that found it holding
  the scope lock had left them to it.
- A preparation asks the split for its sessions once: the container is
  retired, or its replacement deferred, before the home volume is seeded
  (`_retire_drifted_container`, then `_run_container`). The session check
  moved to `remote/sandbox_sessions.py` and `SandboxReplacementDeferred` to
  `domain/errors.py`, which brings `remote/sandbox.py` back under 1000 lines.
  The runtime manager reacts to the typed error for every session start (a
  command's, a candidate's, recovery's native resume), not to a reason string
  in one of them.
- Reopening a stream has one budget: an attempt that brings no frame, refused
  or dropped at once, takes the next of the waits 0.5, 1, 2, 4, 8 and 8
  seconds (23.5 in all, up from 15.5, to leave a split its 15 second
  keepalive to notice a stream that is gone), and the time an attempt takes to
  be refused no longer counts as time a stream was held open.
- One predicate says whether a turn continues on its split
  (`runtime/split_sessions.py`), for shutdown, lease loss and the
  coordinator. `CommandProcessor.let_go` replaces `_on_stale_owner` and the
  coordinator's own copy of it; a worker that loses its lease drops its
  fences, then detaches and closes in one go. Detaching at shutdown runs for
  all runtimes at once.
- Updated ADR 0009 and
  [Split session reattach decision](decisions/split-session-reattach.md).
- No HTTP API or event shape changed, and no split code.
- The unit and runtime suites pass; no live gate was rerun for these fixes.
- Checked against repository baseline
  `eafb5f62c3c725cc34117b19ca463cf004c4a87b`, with the change uncommitted.

## [2026-11-13] fix | Second review of the restart that keeps its turns

- A second strict review of the uncommitted change above found defects in
  how a reattach's outcome was read and in the two-pass recovery.
- A reattach now ends as adopted, given up or left
  (`Reattach` in `runtime/split_sessions.py`). Only the split's own verdict
  gives a session up: `not_found`, `invalid_cursor`, `conversation_busy`
  after the waits, `protocol_error` for a split that cannot be reached, or no
  answer in time. Before, every failure but a cancellation and a stale owner
  did: the process row was committed on the snapshot read before the split
  was asked, so an approval answered during a reattach made the commit
  conflict and the session of the answered turn was closed. The row is now
  committed on the state as it is after the split answered, and again when
  its version moves.
- A reattach that is refused its recovery slot (the manager is shutting down
  or at capacity, or a command just started a runtime) leaves the session as
  it was, and the conversation is parked for a later recovery. Before, the
  refusal failed the recovery for good: the turn stayed in flight with no
  runtime, and the failure path closed the runtime a command had started.
- Giving a session up clears its cursor before it closes the session, so a
  cursor that cannot be cleared never names a closed session.
- A recovery pass ends as done, needing the sandbox, or parked
  (`_Recovered`). `_recover_owned` lost its `sandbox` flag: the first pass
  is `_recover_without_sandbox`, and `_pass` decides in one place what a
  pass that raised comes to. `run_initial_recovery` no longer drops the
  result for a conversation it already owned.
- `not_attempted` (`domain/errors.py`) names what a session start fails with
  when the harness was not asked. The command worker's retry list and
  recovery read it; a native resume refused for lack of a slot or over a
  moved version is parked instead of falling back to a handoff.
- A handoff that settles its turn and then finds its sandbox not ready goes
  on at the next pass. Before, that pass decided again, found nothing live,
  and completed the recovery without a handoff.
- A parked conversation whose session a command started meanwhile has its
  lost turn settled; before, its recovery was completed without a decision
  and the turn stayed `running` on a session that never ran it.
- A command's claim no longer takes over a conversation whose owner is gone
  while a delivery is in flight (`_acquire_conversation_owner`); recovery
  claims it first.
- A recovery that ends for lack of room counts as complete when parked
  conversations hold the slots, so the worker does not refuse prompts and
  interrupts behind them.
- `SplitSessions` (`runtime/split_sessions.py`) took the split-session part
  of `RuntimeManager` (reattach, letting go, the idle sessions of an
  outdated sandbox), `ManagedRuntime` moved to `runtime/managed_runtime.py`,
  the split error mapping to `remote/split_errors.py`, and the transition
  that settles unobservable work to `application/recovery.py`
  (`settle_outcome_unknown`). `runtime/manager.py` went from 2249 to 1947
  lines (2085 before the change), `worker_coordinator.py` from 1215 to 1213,
  `remote/adapter.py` from 981 to 940.
- `shares_sandbox` is part of `SplitStreamAdapter`; `prepare_launch_snapshot`
  releases its probe adapter with `release_probe_adapter`. A detach no longer
  marks the runtime's terminal status as persisted to steer its teardown.
- `RemoteHarnessAdapter` keeps its reopen waits in `_ReopenWaits`, raises a
  transport failure of a stream open as `protocol_error`, and does not ask
  the split again once it was closed during a wait. `CommandProcessor`
  drops a lost fence's batch where it drops the fence; `_quiesce_pump` is
  back to stopping the pump and flushing, and `cancel_pump` is gone.
- Updated ADR 0009,
  [Split session reattach decision](decisions/split-session-reattach.md),
  [Runtime isolation architecture](architecture/runtime-isolation.md) and
  [Adapter protocol](interfaces/adapter-protocol.md).
- No HTTP API or event shape changed, and no split code.
- The unit and runtime suites pass (1667 tests) and Pyrefly reports no
  error; no live gate was rerun for these fixes.
- Checked against repository baseline
  `eafb5f62c3c725cc34117b19ca463cf004c4a87b`, with the change uncommitted.

## [2026-11-15] ingest | Codex has network under a sandbox policy

- Added [Codex network under a sandbox policy amendment](../raw/product/codex-policy-network-amendment.md),
  approved by the user after Agentbahn run 189, whose yolo Codex step could
  not download a PyPI package its policy admits nor bind its HTTP client
  tests' loopback server.
- Updated [Provider Adapters](architecture/provider-adapters.md) and
  [Project sandbox policies](requirements/project-sandbox-policies.md)
  against `2168073bf00764d462ebda74ecd723861bef1c54` plus the working tree:
  `git_workspace_config` turns `network.enabled` on in the workspace-write
  profile whenever the session has a workspace grant, which the proxy sends
  only under a policy; without one Codex keeps its network denial.
- `tth-codex` tests pass (168), including a loopback server in the pinned
  Codex sandbox; no live gate was rerun.

## [2026-11-15] update | A grant turns Codex's network on explicitly

- Updated [Provider Adapters](architecture/provider-adapters.md) against
  `6b3a692249d9b679aba9e01af206a4755ca57a34` plus the working tree, after a
  strict review of that commit: the profile no longer infers a policy from
  the presence of a workspace grant. `WorkspaceGrant.network`, set only by
  `IsolatedSandbox.workspace_grant`, turns `network.enabled` on, so a grant
  sent for another reason cannot open Codex's network. A split image built
  before the field refuses it as it refuses a grant (Codex with a rebuild
  hint, Claude Code starting without one).
- `tth-codex` (169), `tth-claude` (319) and the root unit suite (1410) pass;
  no live gate was rerun.

## [2026-11-15] update | Test run times are logged and the suites run faster

- Updated [Development Guidelines](operations/development-guidelines.md)
  against `08e034bcb9148921da5b6ca56473163059b2374c` plus the working tree:
  `docs/test-run-times.md` is an append-only log of suite wall times, written
  by `scripts/record_test_times.py`; coverage uses the `sysmon` core; the CI
  PostgreSQL job runs its service database without `fsync`, and the provider
  and PostgreSQL gates run under xdist.
- The root suite (1666 tests) and every split suite pass; no live gate was rerun.

## [2026-11-15] ingest | TTH moves from SQLite to PostgreSQL through TTH_DATABASE_URL

- Added the source
  [Deployment: PostgreSQL through TTH_DATABASE_URL and the SQLite copy](../raw/engineering/deployment-postgresql.md),
  a snapshot of the database section of `docs/deployment.md`.
- Updated [Deployment](operations/deployment.md) and the
  [Persistence decision](decisions/persistence.md) against
  `ce56569699e7a2c6f97e37978bfb28f167816d4e` plus the working tree: `host/settings.py` uses PostgreSQL when
  `TTH_DATABASE_URL` is set (parsed by
  `src/talktoharnesses/django/database_url.py`, which the PostgreSQL test
  settings reuse), the LISTEN connection keeps the database `OPTIONS`, the
  `host` extra installs Psycopg, and `talktoharnesses_copy_database` copies a
  SQLite database into a migrated, empty PostgreSQL one with every key kept,
  then verifies it field by field.
- The unit suite and the PostgreSQL lane (`scripts/ci/run.sh postgres`, with
  `tests/test_copy_database.py`) pass; the cutover of Agentbahn's running
  `tth` service has not been made.

## [2026-11-16] ingest | The SQLite copy handles values PostgreSQL refuses and keeps key high-water marks

- Added the source
  [Deployment: values PostgreSQL refuses and SQLite's key high-water mark](../raw/engineering/deployment-postgresql-copy-values.md),
  a snapshot of the updated "Moving from SQLite to PostgreSQL" section of
  `docs/deployment.md`.
- Updated [Deployment](operations/deployment.md) against `a073933` plus the
  working tree: `talktoharnesses_copy_database` refuses, before writing, a
  source with text longer than a `CharField`'s `max_length` or a NUL in text or
  JSON, naming each column; shortens `talktoharnesses_tool.tool_name` values
  from before `limit_tool_name` the way new writes are and verifies them
  shortened; and moves each sequence past SQLite's `AUTOINCREMENT` high-water
  mark so a deleted user's key is not reissued.
- `tests/test_copy_database.py` passes in the PostgreSQL lane; its new cases
  fail against `a073933`.

## [2026-11-16] implement | The proxy image stays on SQLite, and URL errors never repeat the password

- [Deployment](operations/deployment.md): the `tth-proxy` image sets
  `TTH_DATABASE_URL` blank, like its `TTH_DB_PATH`, so the env file
  `deploy/run-proxy.sh` mounts (Agentbahn's, which may name a PostgreSQL the
  image has no driver for and cannot reach at `127.0.0.1`) leaves it on its own
  SQLite file. `deploy/run-proxy.sh` says so when its first start takes over the
  host's SQLite file while `TTH_DATABASE_URL` is set.
- `src/talktoharnesses/django/database_url.py` no longer puts urllib's port
  error in its message: with an unencoded `/`, `?` or `#` in the password,
  that error held the password. `tests/unit/test_host_settings.py` covers all
  three.
- Evidence baseline: `0941baa` on `feature/postgres-migration`.

## [2026-11-17] implement | Faster turns: streamed Claude text, warm sessions, one probe fewer

- Added the source
  [Snappy Chat Approved Plan](../raw/product/snappy-chat-approved-plan.md),
  the TalkToHarnesses part of the plan a user approved for Agentbahn's chat.
- [Submit Turns and Stream Events](requirements/submit-turns-and-stream-events.md):
  the first delta after a quiet spell commits at once; a committed command
  wakes its process's worker; a PostgreSQL stream keeps its connection while
  events come; Claude Code streams text and reasoning as they are written;
  OpenCode's reasoning is no longer published as message text; Codex,
  OpenCode and Prime Agent no longer let a secret split across deltas
  through; Cursor, Grok and Antigravity, which published what the model
  wrote unredacted, redact it as it streams; a runtime's idle period counts
  from its last activity. Recorded as a gap: the Claude Code frames are
  unverified against a live session.
- [Probe and Configure Harnesses](requirements/probe-and-configure-harnesses.md):
  a session create reuses the probe made just before it, in all eight
  splits; Muse's and OpenCode's own caches are gone.
- [Host Django ASGI with Readiness](requirements/host-django-asgi-with-readiness.md):
  the refresh loop waits after a pass that refreshed nothing.
- [Development Guidelines](operations/development-guidelines.md) and
  [Split Services](decisions/split-services.md): the drift check requires the
  streaming contract and probe reuse tests in every split.
- `AsyncTalkToHarnessesClient` takes `verify`, so a caller that builds many clients (Agentbahn builds one per
  call) can share one TLS context instead of loading the CA bundle each time (`tests/unit/test_client.py`).
- Evidence baseline: `f865150` plus the working tree of `feature/snappy-chat`.

## [2026-11-17] implement | One streamed-text helper for every split, one redaction marker

- A strict code review of `feature/snappy-chat` found the streaming
  redaction written seven ways; this pass fixes its findings without
  changing the approved behavior.
- [Submit Turns and Stream Events](requirements/submit-turns-and-stream-events.md):
  every split streams text and reasoning through the vendored `StreamedText`
  (`shared/streamed_text.py`); Claude Code builds a completion from its
  complete blocks in start order and publishes a stopped block's lost tail;
  a secret reads `[REDACTED]` everywhere (it read `***` in Claude Code,
  Codex, OpenCode and Prime Agent); Muse publishes a message that arrives
  complete as one delta; the supervisor's process events no longer move
  `updated_at` (`append_supervision_events`), which replaced the idle reap's
  own bookkeeping; the event stream's connection policy is one object.
- [Split Services](decisions/split-services.md): the drift check requires
  only the streaming contract test; `shared/streamed_text.py` and its test
  are vendored.
- Evidence baseline: `546f219` plus the working tree of `feature/snappy-chat`.

## [2026-11-17] repair | Streamed items own their stream; the probe is handed over by id

- A second strict review of `feature/snappy-chat` found the stream
  lifecycle written again in every normalizer, the probe reuse matched by
  configuration through an ambient flag, and runtime logic placed in
  `tth-types`. This pass fixes those findings without changing the approved
  behavior, and adds the `ids` filter Agentbahn asked for.
- [Submit Turns and Stream Events](requirements/submit-turns-and-stream-events.md):
  `StreamedMessage` and `StreamedReasoning` (`shared/streamed_text.py`) own
  a message's or reasoning's started event, deltas, sequence and completion
  in every split; the ACP splits share `acp/text_streams.py`, drift-checked;
  Claude Code's stream steps are a discriminated union, and its complete
  blocks are matched to a streamed run by count, with texts compared only
  for the run CLI 2.1.316 joins into one block; the event stream's
  connection object also gives the request's connection back before the
  stream; the idle reap returns only when to look again.
- [Probe and Configure Harnesses](requirements/probe-and-configure-harnesses.md):
  the probe endpoint returns a `probe_id` and a session create naming it
  goes on with that probe (`ProbeHandoff`, `shared/probe_handoff.py`);
  `tth_types.probe_reuse` is gone. Muse's and OpenCode's discovery caches
  stay gone: every endpoint probe pays its cost again.
- [Create and Manage Conversations](requirements/create-and-manage-conversations.md):
  listing takes `ids`, at most 200 per request.
- [Split Services](decisions/split-services.md) and
  [Development Guidelines](operations/development-guidelines.md): runtime
  logic is vendored, `tth-types` keeps wire schemas and the test-time
  streaming contract; the drift check requires the probe handoff test too.
- Evidence baseline: `132a8e9` plus the working tree of `feature/snappy-chat`.

## [2026-11-17] update | Bump Codex to 0.169.0 for GPT-6.2

Against baseline `7196865` plus this working tree, the Codex split pins
`openai-codex` and `openai-codex-cli-bin` 0.169.0, which is also its floor and
latest verified release. Codex's servers list models by client version: the
0.163.0 runtime was never offered `gpt-6.2-sol` or `gpt-6.2-astra`, which a
0.169.0 client gets. No route or adapter change was needed. The Codex sandbox
live gate passed on the 0.169.0 image with every step at its pin, its
per-turn model step on `gpt-6.2-sol`, and no gateway denials.

## [2026-11-17] update | Gate every harness version bump

[Testing Guidelines](operations/testing-guidelines.md) gain a Harness version
bumps section: a change that bumps a harness's SDK or CLI is done only once
that kind's live gate passes on a split image built with the new version
under a tag of its own (`deploy/build-splits.sh <tag> <kind>`, then the gate
with `TTH_SANDBOX_IMAGE_TAG=<tag>`), and `latest_verified` moves only then.
`AGENTS.md` points to it. Before, the rule was only a passing remark in
[Project sandbox policies](requirements/project-sandbox-policies.md). The
steps are the ones the Codex 0.169.0 bump (`c97c45c`) followed.

## [2026-11-18] update | Status reads retry a deferred sandbox replacement

Against baseline `d61ae538` plus this working tree, reading a sandbox's status
(`SandboxManager.status`, `GET /harnesses/{id}/sandbox`) starts the next try
of a preparation that deferred the sandbox's replacement, and still answers
`preparing`. Before, only a command's lease expiry tried again, so a client
that asked for the preparation once and followed its status, as the prepare
route says to, waited on `preparing` after the sessions holding it up had
ended: Agentbahn run 263 waited 30 minutes after a restart. Recorded in
[Split Session Reattach](decisions/split-session-reattach.md), with test
evidence in `tests/unit/remote/test_sandbox_and_registry.py`.

## [2026-11-17] implement | Turn summaries and conversation usage across conversations

- New reads for a traces view that must not copy TTH's data: `POST /turns/query`
  (turns of many conversations, newest first, with prompt, tool-call count,
  usage and the conversation's harness kind and model) and
  `GET /conversations/usage` (turn counts, token sums and per-currency costs).
  No new table, index or migration.
- Updated [HTTP API map](maps/http-api.md), [HTTP and SSE API](interfaces/http-and-sse-api.md),
  [Official HTTP client interface](interfaces/official-http-client.md) and
  [Python application facade](interfaces/python-application-facade.md).
- Evidence: `src/talktoharnesses/django/persistence.py`,
  `src/talktoharnesses/application/usage_totals.py`, `tests/test_turn_summaries.py`,
  `tests/unit/django/test_api.py`, `tests/unit/test_client.py`.
- Evidence baseline: `7196865` plus the working tree of `feature/traces`.

## [2026-11-18] update | Turn query text_before

- `POST /turns/query` and `query_turns` take `text_before`: with `text`, only
  the prompt's part before that marker's first occurrence is searched, so a
  client's appended context does not match (Django: `StrIndex` and `Substr`).
- Updated [HTTP and SSE API](interfaces/http-and-sse-api.md) and
  [Official HTTP client interface](interfaces/official-http-client.md).
- Evidence: `src/talktoharnesses/domain/models.py` (`TurnSummaryQuery`),
  `src/talktoharnesses/django/persistence.py`, `src/talktoharnesses/client.py`,
  `tests/runtime/memory_persistence.py`, `tests/test_turn_summaries.py`,
  `tests/unit/test_client.py`.
- Evidence baseline: `3ddd782` plus the working tree of `feature/traces`.


## [2026-11-18] refactor | Turn summaries name their conversation

- `TurnSummary.conversation_title` carries the conversation's title, so a
  client listing turns needs no second read for it.
- `TurnUsageProjection.cost` is a `Decimal` (null when the stored string is
  unset or does not parse); `UsageRecord`, `TurnUsageProjection` and
  `TokenTotals` share `TokenCounts`.
- The service bounds a request's conversation ids with one check
  (`check_id_count`): `list_conversations` and `conversation_usage` at 200,
  `query_turn_summaries` at 1000, each 422 `invalid_state` over it.

## [2026-11-18] refactor | Turn summary models in their own module, unused fields removed

- The turn-summary and conversation-usage models (`TurnSummary`,
  `TurnSummaries`, `TurnSummaryQuery`, `CostTotal`, `ConversationUsage` and
  the prompt and conversation-id limits) moved from `domain/models.py` to
  `domain/turn_summaries.py`; `talktoharnesses.domain` still exports them.
- `UsageRecord` extends `TurnUsageProjection` (`TokenCounts` with cost and
  currency) with its turn and conversation ids. `TokenTotals` is gone;
  `ConversationUsage.tokens` and `uncosted_tokens` are `TokenCounts`.
- Removed fields no caller used: the `models` filter of `TurnSummaryQuery`
  and `query_turns`, `ConversationUsage.reported_turns` and `last_turn_at`,
  and `TurnSummary.terminal_reason`.
- Updated [HTTP and SSE API](interfaces/http-and-sse-api.md),
  [Official HTTP client interface](interfaces/official-http-client.md),
  [Python application facade](interfaces/python-application-facade.md) and
  [HTTP API map](maps/http-api.md).
- Evidence: `src/talktoharnesses/domain/turn_summaries.py`,
  `src/talktoharnesses/domain/models.py`, `src/talktoharnesses/application/usage_totals.py`,
  `src/talktoharnesses/django/persistence.py`, `src/talktoharnesses/client.py`,
  `tests/test_turn_summaries.py`, `tests/unit/test_client.py`.
- Evidence baseline: `20e67a6` plus the working tree of `feature/traces`.

## [2026-11-19] change | Cache-inclusive input tokens, Claude adds its cache reads back

- `UsageUpdatedPayload`, `UsageFields` and `TurnUsage` (tth-types) document
  the canonical meaning: `input_tokens` is all of the turn's input, cached part
  included, and `cached_input_tokens` is that cached part, a subset of it. No
  behavior change in tth-types.
- The Claude adapter reports `input_tokens` as Anthropic's reported input plus
  its cache reads (`cache_read_input_tokens`, `cacheReadInputTokens` per model),
  in `_input_with_cache_reads` on the per-message path and the terminal result
  path. Cache creation is not added; unreported input stays unreported; carried
  steer usage is summed, not normalized again.
- Decision: stored history is not migrated. Events and usage rows already
  stored keep what Claude reported; only new turns get the canonical meaning.
- Recorded as a gap: the meaning is not in the approved product source, and
  OpenCode's and Prime Agent's provider records count input apart from cache
  reads while their adapters map it straight through; Antigravity and Muse
  Code's running frames are undetermined.
- Updated [Report harness token usage](requirements/report-harness-token-usage.md)
  and [Conversation event](domain/conversation-event.md).
- Evidence: `tth-types/src/tth_types/events.py`, `tth-types/src/tth_types/usage.py`,
  `tth-claude/src/tth_claude/harness/normalizer.py`,
  `tth-claude/tests/harness/test_normalizer.py`.
- Evidence baseline: `3ed2966` plus the working tree of `feature/usage-by-model`.

## [2026-11-19] change | OpenCode and Prime Agent add their cache reads back

- The cache-read rule moved to `input_with_cache_reads` in
  `tth-types/src/tth_types/usage.py`; the Claude adapter calls it in place of
  its own helper.
- OpenCode (`tokens.input` plus `tokens.cache.read`) and Prime Agent (`input`
  plus `cacheRead`) now report cache-inclusive `input_tokens`, closing that
  part of the gap in
  [Report harness token usage](requirements/report-harness-token-usage.md).
  Their stored turns are not migrated, as for Claude.
- Evidence: `tth-types/tests/test_usage.py`,
  `tth-opencode/tests/harness/test_normalizer.py`, `test_adapter.py`,
  `tth-prime-agent/tests/harness/test_normalizer.py`.

## [2026-11-19] implement | Model call capture: the full prompt of each model call

- A turn's model calls are read back from the harness's own session records
  when the turn ends (not from its network traffic) and served per turn by
  `GET /conversations/{id}/turns/{turn_id}/model-calls` (service and client
  `get_turn_model_calls`): every call's sections in order, each section once
  with the call of the conversation that sent it first, and each call's
  usage, cached input tokens included.
- `tth_types.model_calls` gains `TurnModelCallsReport` (an adapter's answer:
  status, capture when recorded, reason); `tth_types.adapter` gains the
  optional `ModelCallReader` capability. Every split serves
  `GET /v1/sessions/{sid}/turns/{turn_id}/model-calls`, `not_recorded` for an
  adapter without it. Only Codex reads its records (its thread's rollout
  JSONL, `tth-codex/src/tth_codex/harness/rollout.py`); its compaction
  handling follows field names read from the 0.169 binary, unverified on a
  compacted rollout.
- The worker reads the adapter in the background after the turn's terminal
  events are committed and stores the answer in three new tables, never in
  the event log (migration `0009_model_calls`); runtime close waits up to
  10 s for reads still asking its session. Conversation deletion removes the
  rows; retention pruning hands sections on to the next call that sends them.
- Added [Model call capture](interfaces/model-call-capture.md); updated
  [Adapter protocol](interfaces/adapter-protocol.md),
  [HTTP and SSE API](interfaces/http-and-sse-api.md),
  [Official HTTP client interface](interfaces/official-http-client.md),
  [Python application facade](interfaces/python-application-facade.md),
  [HTTP API map](maps/http-api.md),
  [Persistence and event sequencing](architecture/persistence-and-event-sequencing.md),
  [Provider adapters](architecture/provider-adapters.md) and the index.
- No live gate checks a capture yet; the split images and the proxy need
  rebuilding, and the proxy's database migrating, for it to work live.
- Evidence: `src/talktoharnesses/application/model_calls.py`,
  `src/talktoharnesses/django/persistence.py`, `tth-codex/src/tth_codex/harness/rollout.py`,
  `tests/test_model_calls.py`, `tests/unit/application/test_model_call_reads.py`,
  `tth-codex/tests/harness/test_rollout.py`.
- Evidence baseline: `3ed2966` plus the working tree of `feature/trace-model-context`.

## [2026-11-19] refactor | Model call capture: one envelope, texts read per call

- After a strict code review of `feature/trace-model-context`. `TurnModelCalls`
  now has the same envelope as `TurnModelCallsReport`: `status`, `reason`, and
  a `capture` (`RecordedModelCalls`) set exactly when recorded. The empty
  `ModelCall` subclass and the `StoredTurnModelCalls` dataclass are gone;
  `ModelCallCapture` is now `ModelCall`. Both captures refuse a call naming
  a section they do not list.
- A turn's calls are served with each section's length (`characters`, a new
  `PromptSectionRecord` column in migration `0009_model_calls`) but not its
  text; `GET /conversations/{id}/turns/{turn_id}/model-calls/{index}/sections`
  (service, persistence and client `get_model_call_sections`) serves one
  call's texts.
- `tth_types.adapter.read_model_calls` answers `not_recorded` for an adapter
  without `ModelCallReader`; every split route and the worker use it.
  `TERMINAL_TURN_STATUSES` moved to `tth_types.enums`, replacing three copies.
  The Django storage moved to `django/model_call_store.py`; the in-memory
  store now works out first calls from its reports, so pruning hands
  sections on there too.
- The Codex reader is split into a section builder and a call reader, and
  waiting for and redacting the rollout moved from the adapter into
  `rollout.await_turn_model_calls`. It drops handling no Codex since 0.114
  writes: compactions without a replacement history, calls closed by new
  input instead of a usage record, and usage records with no call open.
- Updated [Model call capture](interfaces/model-call-capture.md),
  [Adapter protocol](interfaces/adapter-protocol.md),
  [HTTP and SSE API](interfaces/http-and-sse-api.md),
  [Official HTTP client interface](interfaces/official-http-client.md),
  [Python application facade](interfaces/python-application-facade.md) and
  [HTTP API map](maps/http-api.md).
- Evidence: `tth-types/src/tth_types/model_calls.py`,
  `src/talktoharnesses/application/model_calls.py`,
  `src/talktoharnesses/django/model_call_store.py`,
  `tth-codex/src/tth_codex/harness/rollout.py`, `tests/test_model_calls.py`,
  `tests/unit/application/test_model_call_reads.py`,
  `tth-codex/tests/harness/test_rollout.py`.
- Evidence baseline: `3ed2966` plus the working tree of `feature/trace-model-context`.

## [2026-11-21] fix | Claude Code runs no background work; Grok and Cursor report a token count of 0

- Agentbahn run 269 (2026-11-20) failed as run 36 had: the model started the
  full test suite in the background, armed a `Monitor` on it and ended its
  turn saying it would finish when the monitor reported. Nothing resumes a
  session after its turn, so no JSON answer came. The follow-up turn resumed
  the session after its sandbox was released; the CLI ran a
  `task-notification` native turn without the model (no tokens), and its
  result ended the follow-up turn with no reply. The fix written for run 36
  (2026-11-05) never reached master; it is ported onto the `TurnLifecycle`
  split here.
- A result whose `origin` is a message the CLI injected now ends no turn.
- The CLI runs with background tasks and cron disabled, and without
  `ScheduleWakeup`, `Monitor` and `Workflow`.
- The Grok and Cursor ACP normalizers report a token count of 0 instead of
  dropping it, as Antigravity's already did.
- Updated [Steer, Interrupt, and Switch Harness](requirements/steer-interrupt-and-switch-harness.md)
  and [Report harness token usage](requirements/report-harness-token-usage.md).
- Evidence: `tth-claude/src/tth_claude/harness/adapter.py`, `lifecycle.py`,
  `schemas.py`, `tth-grok/src/tth_grok/acp/normalizer.py`,
  `tth-cursor/src/tth_cursor/acp/normalizer.py`,
  `tth-claude/tests/harness/test_lifecycle.py`, `test_adapter.py`,
  `test_native_frames.py`, `tth-grok/tests/acp/test_normalizer.py`,
  `tth-cursor/tests/acp/test_normalizer.py`.
- Evidence baseline: `1320d16` plus the working tree of `fix/in-progress-harness-fixes`.

## [2026-11-21] update | Antigravity on agy 1.5.14

- The image pins agy 1.5.14 (build 5302690847260672), from the installer's
  `manifests/linux_amd64.json` (its `linux_x64.json` is gone). The floor stays
  1.4.12; `latest_verified` is `agy-1.5.14`.
- agy 1.5 sends ACP `usage_update` context-window figures (`used`, `size`),
  also before the first turn. The shared ACP schema (Antigravity, Cursor, Grok)
  admits the two fields, and the Antigravity normalizer drops such an update
  outside a turn instead of closing the connection on a protocol fault. They
  carry no token counts, so usage still comes from the prompt response.
- agy 1.5 advertises modes (`default`, `accept-edits`, `auto`, `plan`) through
  the `mode` option, and the probe publishes all four (user decision,
  2026-11-21). `accept-edits` and `auto` approve some actions inside agy
  without asking TTH (in `auto`, commands agy judges safe also bypass TTH's
  `approval_only` command guard), and `plan` hands its plan to an execution
  model that edits, so none is read-only.
- Review fixes: `_set_model` and its `_apply_effort` pass `skip_if_current=False`
  so an out-of-order async `config_option_update` cannot skip a model switch or
  effort re-application; `exercise_permissive_mode` asserts `turn_completed` and
  usage; `_RECOMMENDED_MARK` filters empty labels; `_AGY_READER` bounds-checks
  length-delimited protobuf fields and returns any valid model id from field
  10.1.28 instead of falling back to the helper-model scraper; cleared stale
  "no modes" notes in `antigravity.json`, `SUPPORTED_HARNESSES.md`, and
  `probe-and-configure-harnesses.md`; added unit tests for modes, stale
  `config_option_update`, 1.5.14 fixture normalization, `10.1.28` / `xhigh`
  records, `exercise_permissive_mode`, and `_RECOMMENDED_MARK`.
- Live: the Antigravity gate passed with every step verified; a confirming run
  failed only the per-turn model step once (agy recorded the `gemini-4-neon`
  turn on `gemini-3.8-flash` after reporting the switch), which four direct
  ACP runs did not reproduce. It now states
  `modes` and proves `accept-edits` is applied with the new `permissive_mode`
  step, reads each turn's model from `executor_metadata` field 10.1.28 (rows
  now also list helper models), configures `effort="low"` (agy 1.5 defaults
  to high, where the model investigated `allow_session`'s prompt instead of
  running it), and accepts a structured answer without the model's
  `(Recommended)` mark. No gateway route changed.
- Updated [Unified harness adapters](capabilities/unified-harness-adapters.md),
  [Probe and configure harnesses](requirements/probe-and-configure-harnesses.md),
  [Project sandbox policies](requirements/project-sandbox-policies.md),
  [Compatibility and adapters](maps/compatibility-and-adapters.md),
  [Provider adapters](architecture/provider-adapters.md) and
  [Testing guidelines](operations/testing-guidelines.md).
- Evidence: `scripts/render_dockerfiles.py`, `tth-antigravity/Dockerfile`,
  `tth-antigravity/src/tth_antigravity/acp/normalizer.py`,
  `tth-antigravity/src/tth_antigravity/acp/schemas/base.py`,
  `tth-antigravity/src/tth_antigravity/data/compatibility/antigravity.json`,
  `tth-antigravity/tests/fixtures/agy-1.5.14-command-question-usage.jsonl`,
  `tth-antigravity/tests/acp/test_normalizer.py`, `tests/live/gate.py`,
  `tests/live/native_records.py`, `tests/live/test_antigravity_sandbox_live.py`.
- Evidence baseline: `9948509` plus the working tree of `feature/agy-1-5-14`.

## [2026-11-22] implement | ModelCallReader for all remaining harness splits

- Implemented `tth_types.adapter.ModelCallReader` across all seven remaining
  splits (`tth-antigravity`, `tth-claude`, `tth-grok`, `tth-prime-agent`,
  `tth-opencode`, `tth-cursor`, `tth-muse`), alongside `tth-codex`.
- Each split reads from its harness's own on-disk records, applies session
  redaction patterns before cutting and digesting sections, polls briefly for
  late flushes, never raises on missing/corrupt files (`UNAVAILABLE`), and
  reports any section kinds the harness omits in `unrecorded`:
  - `tth-claude`: reads `api-request-shape`/`api-request-blob`/`api-request`
    plus `user`/`assistant` JSONL (`unrecorded=()` on CLI 2.1.300+, fallback
    `(INSTRUCTIONS, TOOLS)` on older files).
  - `tth-antigravity`: decodes protobuf `steps` and `gen_metadata` in
    `conversations/<session_id>.db` (`unrecorded=(INSTRUCTIONS, TOOLS)`).
  - `tth-grok`: reads `chat_history.jsonl`, `tool_definitions.json`,
    `system_prompt.txt`, `events.jsonl` and single-call `usage.json`
    (`unrecorded=()` when both instructions and tools are present).
  - `tth-prime-agent`: reads the session JSONL (`session.native_session_id`,
    `unrecorded=(INSTRUCTIONS, TOOLS)`).
  - `tth-opencode`: reads `opencode.db` across v1 (`message`/`part`) and v2
    (`session_message` + `instruction_state`/`instruction_blob`).
  - `tth-cursor`: walks the `latestRootBlobId` protobuf DAG in `store.db`
    (`acp-sessions/` or `chats/`, `unrecorded=(TOOLS,)`).
  - `tth-muse`: reads `runtime.session` run events in `session.jsonl`
    (`unrecorded=(TOOLS,)`).
- Added a `model calls` step (`check_model_calls`) to `tests/live/gate.py` and
  ran all 8 provider live sandbox gates against private image tag `model-calls`:
  - `model calls` verified live over HTTP for 7/8 providers (`antigravity`,
    `claude`, `codex`, `cursor`, `muse`, `opencode`, `prime-agent`).
  - Full gates passed for `antigravity`, `claude`, `codex`, and `cursor`
    (expected `MissingUsage` xfail). Unrelated step failures occurred in
    `opencode` (`gateway denials: egress_denied github.com`), `muse`
    (`rtk rules`), and `prime-agent` (empty provider replies on resume/steer/
    import/switch). `grok` (CLI `1.0.77`, `ahead_of_verified`) timed out on
    every turn (`create`, `rtk rules`, `warm resume`, `cold resume`), so no
    Grok turn completed for live `model calls` verification.
- Updated [Model call capture](interfaces/model-call-capture.md) and
  [Provider adapters](architecture/provider-adapters.md).
- Evidence: `tth-{antigravity,claude,grok,prime-agent,opencode,cursor,muse}/src/tth_*/harness/{model_calls,adapter}.py`,
  `test_model_calls.py` in each split, and `tests/live/gate.py`.
- Evidence baseline: `c67f05d` plus uncommitted changes.

## [2026-11-23] update | Capture Antigravity system instructions, tools, and wrapped messages from gen_metadata

- `tth-antigravity/src/tth_antigravity/harness/model_calls.py` now extracts
  named system prompt sections (field 1.16, fallback flat system prompt in
  field 1.1), tool declarations (field 1.8, `role=None`), and wrapped
  user/tool messages keyed by `(step_idx, role)` (field 1.2) from
  `gen_metadata`, reporting `unrecorded=()` when both instructions and tools
  are present.
- Preserves step 0's wrapped message by mapping missing field 18 to step 0
  only for the opening non-`<CONTEXT_SUMMARY>` user message (ignoring later
  synthetic messages and empty-inner rows), and limits `_STEP_SYSTEM_MESSAGE`
  deduplication to text inside `<SYSTEM_MESSAGE>...</SYSTEM_MESSAGE>` blocks
  extracted from wrapped `gen_metadata` messages.
- Updated [Model call capture](interfaces/model-call-capture.md).
- Evidence: `tth-antigravity/src/tth_antigravity/harness/model_calls.py`,
  `tth-antigravity/tests/harness/test_model_calls.py`.

## [2026-11-23] fix | Every sandbox gets 2048 pids; a refused process is named, not provider_incompatible

- Every harness kind's sandbox gets 2048 pids by default, which operators
  change with `TTH_SANDBOX_PIDS_LIMIT` (`SandboxConfig.pids_limit`, forwarded
  by `deploy/run-proxy.sh`, documented in `deploy/README.md`). It replaces the
  per-kind `pids_limit()`, which gave Grok 2048 and the rest 512. Ten concurrent Codex
  sessions (35-40 threads each) beside another run's sessions reached the 512
  limit (`pids.events` max 426), and model discovery failed with EAGAIN,
  `can't start new thread`, or Codex unable to open its state database.
- A failed Codex model listing no longer reports `provider_incompatible`: a
  refused fork or thread (`tth_types.errors.process_limit_reached`) raises
  `sandbox_unavailable` with reason `process_limit_reached`, anything else
  `runtime_start_failed`.
- Updated [Probe and configure harnesses](requirements/probe-and-configure-harnesses.md)
  and [Sandbox toolchain hygiene](decisions/sandbox-toolchain-hygiene.md).
- Evidence: `src/talktoharnesses/remote/sandbox.py`, `tth-types/src/tth_types/errors.py`,
  `tth-codex/src/tth_codex/harness/probe.py`, `tth-types/tests/test_process_limit.py`,
  `tth-codex/tests/harness/test_probe.py`, `tests/unit/remote/test_sandbox_and_registry.py`.
- Evidence baseline: `28cdb79` (branch `fix/codex-pids-limit`, from `1d3a77a`).

## [2026-11-28] fix | A submit the split may not have received is sent again, then settled at once

- `RemoteAdapter.submit` sends a turn again after an attempt that may not have
  reached the split (`SplitDeliveryUncertain`: a dropped connection, or a
  gateway 502/503/504), with the answers' waits (`deliver_with_retries` in
  `remote/split_errors.py`). Every split
  replays a duplicate submission's outcome and refuses a changed one with
  `idempotency_conflict` (`_join_delivery`, shared with answers), so the turn
  reaches its harness once; closing a session cancels a turn delivery still
  running, as it does answer deliveries.
- A submit that still fails no longer leaves its command `delivery_started` and
  its turn running until an ownership change (a client waited for its own
  timeout). A refusal the split answers before asking its harness
  (`DELIVERY_REFUSALS`/`delivery_refused` in `domain/errors.py`, the rule
  answers now follow too) fails the turn with its code and releases a deferred
  next-turn submit at once. Any other failure, a split's own internal error
  included, retires the runtime and settles the delivery as recovery settles an
  ambiguous one (`recovery.delivery_ambiguous`, `settle_outcome_unknown`): the
  turn ends `turn_outcome_unknown` with `delivery_ambiguous`, which Agentbahn
  submits again.
- A failed submit and a failed answer delivery settle through one
  `CommandProcessor._fail_delivery`: the same refusal rule, the same metric,
  the error raised again for the command's handler, and no turn abandoned while
  the worker lets the conversation go (answers abandoned one while draining
  before). Every failure that gives up on a turn retires its runtime before the
  settlement (`CommandProcessor._end_unobservable_turn`). An event the
  dispatcher refuses now ends the event pump, whose exit settles the turn once
  as an ended stream does, instead of the pump settling it, reading on and
  settling it again; a pump whose runtime was replaced leaves the new runtime
  and its turn alone. The turn-ending transitions moved to
  `application/turn_endings.py`.
- Pages: [Submit Turns and Stream Events](requirements/submit-turns-and-stream-events.md),
  [Resolve approvals and structured questions](requirements/resolve-approvals-and-structured-questions.md).
- Review records: `llm-wiki/raw/reviews/fix-uncertain-delivery-trial-retry/round-01.md`,
  `round-02.md`, `round-03.md`.

## [2026-12-02] fix | Admit Claude Code 2.1.334's account and organization ids

- The credential vault admits `accountUuid` and `organizationUuid`, which
  Claude Code 2.1.334 writes to its login file (`_METADATA_KEYS` in
  `src/talktoharnesses/gateway/credentials.py`); before, every Claude Code
  sandbox from such a login failed to prepare with
  `credential_proxy_unsupported`. A gateway image built before the change keeps
  refusing them until it is rebuilt.
- Page: [Project sandbox policies](requirements/project-sandbox-policies.md).

## [2026-12-02] upgrade | Pin and verify Grok CLI 1.0.98

- Pinned the `tth-grok` split image to Grok CLI `1.0.98` (`11c359439e88`) in
  `scripts/render_dockerfiles.py` (regenerating `tth-grok/Dockerfile`),
  downloading the versioned `.gz` binary directly with SHA-256 verification for
  both `linux-x86_64` and `linux-aarch64` instead of running the unpinned
  `install.sh` script.
- Fixed `tth_grok.harness.model_calls` after the initial live gate failed
  `model calls` on both default and yolo tests: Grok `1.0.98` writes synthetic
  `user` records (`synthetic_reason: "system_reminder"`, `<system-reminder>`)
  ahead of turns in `chat_history.jsonl`, which previously incremented the turn
  counter and misaligned every turn's calls. Synthetic user entries are now kept
  as prompt sections without advancing the turn index.
- Updated `tth_grok.harness.probe` to read per-model labels and reasoning
  efforts (including `xhigh`) from `initialize._meta.modelState`, falling back
  to `grok.json` when absent.
- Live gates (`tests/live/test_grok_sandbox_live.py`, default and yolo) passed
  end to end on `tth-grok:grok-1.0.98` with every step verified and only
  expected gateway denials (an intermediate default run hit a transient upstream
  HTTP 429 during `per-turn model`; the confirming run verified all 22 steps).
- Updated `latest_verified` in
  `tth-grok/src/tth_grok/data/compatibility/grok.json` to `1.0.98 (11c359439e88)`
  and regenerated `SUPPORTED_HARNESSES.md`.
- Pages: [Testing guidelines](operations/testing-guidelines.md),
  [Compatibility and adapters](maps/compatibility-and-adapters.md),
  [Project sandbox policies](requirements/project-sandbox-policies.md).

## [2026-12-04] feature | Fork conversations

- Added the approved source `raw/product/fork-conversations-requirements.md`
  and the requirement [Fork conversations](requirements/fork-conversations.md):
  `POST /conversations/{id}/fork` makes a new conversation on a harness that
  begins with a copy of the source's ended turns and a fresh session told
  them, built on the transcript import path; `TurnProjection.copied` marks
  copied turns and message and tool projections carry conversation-wide
  `order_index`.
- Pages: [HTTP API map](maps/http-api.md),
  [Export and import transcripts](requirements/export-and-import-transcripts.md),
  [Persistent conversations](capabilities/persistent-conversations.md),
  [Product overview](maps/product-overview.md),
  [Requirements by status](maps/requirements-by-status.md) and the index.

## [2026-12-07] update | Index a turn's text when it ends

- A conversation's search document is now rebuilt when a turn is queued or
  ends, on title changes, transcript imports and retention pruning, instead of
  on every tool and assistant-message completion: each rebuild reads the whole
  conversation. Search finds a running turn's replies and tools once it ends.
- Pages: [Search conversations](requirements/search-conversations.md).

## [2026-12-08] fix | Resume Antigravity sessions with session/resume and log ACP fault kind

- Switched `tth-antigravity` from ACP `session/load` to `session/resume`
  (`antigravity_ext.py`, `control.py`, `probe.py`, `adapter.py`,
  `antigravity.json`, `README.md`): on large sessions `agy 1.5.14` streams
  `session/load` history replay notifications asynchronously past its response
  and subsequent responses, which raced `AcpSessionNormalizer` into
  `session/update without an active turn` and closed the ACP connection.
  `session/resume` (advertised via `sessionCapabilities.resume` since the
  `1.4.12` floor) reattaches without history replay while returning the same
  `configOptions`.
- Updated `_describe_fault_details` across all three vendored ACP splits
  (`tth-antigravity`, `tth-cursor`, `tth-grok`) to log explicit protocol-enum
  tag paths (`kind`, `params.toolCall.kind`, `params.update.kind`,
  `params.update.sessionUpdate`, `params.toolCall.rawInput.variant`) without
  logging user content or arbitrary tool arguments.
- Verified with split unit suites (`tth-antigravity` 241, `tth-cursor` 205,
  `tth-grok` 256), `scripts/check_split_drift.py`, `make lint`, and the live
  Antigravity sandbox gate (`tests/live/test_antigravity_sandbox_live.py` on
  `tth-antigravity:fix-agy-resume` with `gemini-4-neon`: all 23 steps verified,
  29 gateway denials all expected).
- Pages: [Provider adapters](architecture/provider-adapters.md),
  [Compatibility and adapters](maps/compatibility-and-adapters.md),
  [Testing guidelines](operations/testing-guidelines.md),
  [Unified harness adapters](capabilities/unified-harness-adapters.md),
  [Probe and configure harnesses](requirements/probe-and-configure-harnesses.md),
  [Floor-and-probe compatibility](capabilities/floor-and-probe-compatibility.md).

## [2026-12-09] feature | Provider login decided (ADR 0010); credential status endpoint

- Accepted [ADR 0010](../raw/engineering/adr-0010-provider-login.md):
  TalkToHarnesses runs each harness CLI's own login on request, in a
  short-lived container of the kind's split image, and keeps the result as a
  managed login. Credentials stay installation-wide. The ADR records, per
  kind, which login command works without a terminal in the `:latest` split
  images of 2026-12-09 (six of eight; OpenCode and Prime Agent need one). No
  login was completed in that check.
- Built the first part, the status read: `GET /credentials` lists every kind's
  `CredentialStatus` (`tth_types.credentials`): state, source, reason and
  message, whether a credential is required, the login file under the home
  directory and the API key variables. `credential_statuses`
  (`src/talktoharnesses/remote/credential_status.py`) reads what
  `HostCredentials` resolves and validates each login file through
  `CredentialVault`, starting no container. The official client has
  `list_credentials`.
- Not built: login flows, the login container, managed logins, sign-out, and
  the permission that gates them.
- Verified with `uv run ruff check .`, `uv run pyrefly check`, the root
  non-live suite under its coverage gate, the `tth-types` suite and
  `wiki_lint`.
- Pages: [Sign in to providers](requirements/sign-in-to-providers.md),
  [HTTP API map](maps/http-api.md),
  [Requirements by status](maps/requirements-by-status.md).

## [2026-12-09] feature | Provider sign-in flows, managed logins and sign-out

- Built the rest of [ADR 0010](../raw/engineering/adr-0010-provider-login.md):
  `POST /credentials/{kind}/logins` starts a sign-in that runs the kind's own
  CLI in a login container made from its split image (pseudo-terminal, no
  mount, default network, removed when the flow ends). A flow carries one
  interaction (`browser`, `device_code`, `credentials`, `terminal`); it can be
  read, answered, cancelled, and followed as server-sent events with its
  terminal output. One flow per kind runs at a time, in the proxy process's
  memory, and expires after 15 minutes.
- Each split package has a `login` module (`tth_<kind>.login`, vendored
  `shared/login_cli.py`, added to `scripts/check_split_drift.py`) that names
  the CLI's login and logout commands and reads the login command's output.
  OpenCode and Prime Agent show their terminal.
- The login file is copied out of the container and kept under
  `TTH_LOGIN_DIR` only when `CredentialVault` accepts it. A kind's login
  resolves as `TTH_SANDBOX_<KIND>_AUTH_FILE`, the managed login, the `$HOME`
  default. `DELETE /credentials/{kind}` runs the CLI's logout command where it
  has one and removes the managed login only. `CredentialStatus` gained
  `can_sign_in` and `has_managed_login`, and reports `managed_login` as a
  source.
- Every sign-in route needs the new Django permission
  `talktoharnesses.manage_provider_logins` (migration
  `0014_provider_login_permission`); `talktoharnesses_issue_token
  --allow-provider-logins` grants it and the proxy container's entrypoint
  passes it unless `TTH_PROVIDER_LOGINS=0`. New error codes:
  `permission_denied` (403) and `login_in_progress`.
- Where the build refined the ADR is in
  [Provider login flows](../raw/engineering/provider-login-flows.md); the ADR
  in `docs/adr/` points to it, and its snapshot in `raw/` is the text as
  accepted.
- Checked on images built from the working tree under the tag `login-trial`:
  real flows of Codex 0.169.0 and Muse Code 1.4.25 reached `device_code`,
  Claude Code 2.1.316 reached `credentials`, Prime Agent 0.10.2 reached
  `terminal`; each was cancelled there, `codex logout` ran on a made-up login,
  and no login container was left. No sign-in was completed, so it is not
  proved that any CLI writes a login file the gateway accepts; the Grok,
  Cursor and Antigravity readers are unit-tested only; the proxy image was
  not rebuilt; no live gate covers a sign-in.
- Verified with `uv run ruff check .`, `uv run pyrefly check`, the root
  non-live suite under its coverage gate, the `tth-types` suite, each split's
  new login tests with its lint, `scripts/check_split_drift.py` and
  `wiki_lint`.
- Pages: [Sign in to providers](requirements/sign-in-to-providers.md),
  [HTTP API map](maps/http-api.md),
  [Requirements by status](maps/requirements-by-status.md).

## [2026-12-10] update | Antigravity input includes cache reads

- agy's ACP `inputTokens` leaves out cache reads (recorded agy 1.5.14 responses:
  input + `cachedReadTokens` + output = total), so Agentbahn saw cached input
  above input and underpriced Antigravity turns. The Antigravity normalizer's
  `_usage_update` now adds `cachedReadTokens` back through
  `input_with_cache_reads`.
- Verified with the `tth-antigravity` suite (260 passed),
  `scripts/check_split_drift.py` and the split's Ruff, isort and Pyrefly checks.
- Pages: [Report harness token usage](requirements/report-harness-token-usage.md).

## [2026-12-10] implement | A sign-in step says what its provider needs first

- Added the source
  [a note on a step](../raw/engineering/provider-login-step-notes.md): the
  first sign-in tried with a real account (Codex, through Agentbahn in a
  trial stack) stopped at OpenAI's page, which refuses the device code of an
  account whose device code sign-in is off; the CLI reports nothing, so the
  flow waits until it expires. The user asked for a hint.
- `tth_types.logins`: the `browser`, `device_code` and `credentials`
  interactions gained an optional `note`, a sentence about the provider for a
  client to show beside the step. `tth_codex.login` sets one on Codex's
  device-code step. The proxy is unchanged.
- Seen in passing and not changed: a login container shows as `unhealthy`,
  because it inherits the split image's health check.
- Verified with `tth-types/tests/test_logins.py`,
  `tth-codex/tests/test_login.py`, the root non-live suite, `ruff`, `pyrefly`,
  `scripts/check_split_drift.py` and `wiki_lint`; the rebuilt Codex image's
  note was read on Agentbahn's page in the trial stack.
- Page: [Sign in to providers](requirements/sign-in-to-providers.md).

## [2026-12-25] implement | Hosts without sandboxes

- Accepted [ADR 0011](../raw/engineering/adr-0011-hosts-without-sandboxes.md)
  (product owner, 2026-12-25): `TTH_SANDBOX_BACKEND=none` runs harnesses as
  local processes, without Docker and on native Windows. It supersedes the
  2026-10-26 rejection of an unsandboxed host harness for such hosts.
- Added `LocalSplits`, its runner and the environment allow-list; the workspace
  runner works on Windows; Claude Code and Codex list `win32`.
- Fixed on the way: a Claude approval for the `PowerShell` tool, its shell on
  Windows, did not show the command. It does now, and stays manual-only.
- Verified with the root and split suites on Linux, the new tests on Windows,
  and one real turn each of Claude Code and Codex on native Windows. The Claude
  turn ran before the `PowerShell` fix, which a unit test covers.
- Pages: [Hosts without sandboxes decision](decisions/hosts-without-sandboxes.md),
  [Deployment](operations/deployment.md).

## [2026-12-25] implement | More harnesses on Windows without sandboxes

- `tth-harness` runs without a sandbox and on native Windows: a loopback
  provider relay, Git's bash for its commands, Job Objects for their process
  trees, and edits that keep a file's line endings. Its manifest lists `win32`
  after a real turn and an interrupt there against a stand-in provider.
- The seven other kinds' splits hold their processes the same way
  (`shared/windows_job.py`) and pass their suites on Windows. Their manifests
  stay Linux only until each has a real turn there.
- Muse's per-process settings no longer need the privilege to make symbolic
  links on Windows.
- Pages: [Hosts without sandboxes decision](decisions/hosts-without-sandboxes.md).

## [2026-12-25] implement | OpenCode on Windows without sandboxes

- OpenCode lists `win32` after real turns of 1.19.5 on native Windows: a
  command, a follow-up, an interrupt, an allowed and a denied approval, and a
  turn after a proxy restart.
- Cursor Agent, Grok and Antigravity start on Windows but stay Linux only;
  Prime Agent publishes no Windows build.
- Pages: [Hosts without sandboxes decision](decisions/hosts-without-sandboxes.md).

## [2026-12-25] implement | OpenCode asks before commands and edits

- Without `yolo`, OpenCode asks before each command and file change, sandboxed
  or not, also when the project's `opencode.json` allows them; it used to ask
  only when that file said so. Its approvals are named after what is asked for
  (`bash`, `edit`) instead of `tool`.
- Real turns of 1.19.5 on Windows: a command, an edit, a denied edit, a
  sub-agent's command, a project that allows and denies, Plan mode and `yolo`.
- Pages: [Resolve approvals and structured questions](requirements/resolve-approvals-and-structured-questions.md),
  [Hosts without sandboxes decision](decisions/hosts-without-sandboxes.md).

## [2026-12-26] implement | Renew the client's token while serving; sign in without sandboxes

- With `TTH_TOKEN_OUTPUT_FILE` set, the running host keeps that file's token
  valid: it checks at start and every six hours. Before, only starting the
  container renewed it.
- `python host/manage.py talktoharnesses_login <kind>` signs a harness in with
  its own CLI in the terminal, on a host without sandboxes; the splits' login
  commands work on Windows.
- Pages: [Deployment](operations/deployment.md),
  [Hosts without sandboxes decision](decisions/hosts-without-sandboxes.md).

## [2026-12-26] implement | Fork a conversation through one of its turns

- `POST /conversations/{conversation_id}/fork` and the client's
  `fork_conversation` accept an optional `through_turn_id`: the fork's copied
  history ends with that turn. Without it, everything that ended is copied,
  as before.
- Verified with `tests/unit/application/test_conversation_fork.py`,
  `tests/test_fork_persistence.py`, `tests/unit/django/test_api_fork.py` and
  `tests/unit/test_client.py`.
- Pages: [Fork conversations](requirements/fork-conversations.md) and the
  [HTTP API map](maps/http-api.md).

## [2026-12-26] update | Claude Code 2.1.358 for Opus 5.6

- Claude Code moved to `claude-agent-sdk` 0.2.205 (bundled CLI 2.1.358), and
  its floor to that pair: the split runs only the CLI its pinned SDK bundles.
  The notes no longer say explicit CLI paths are accepted; no code took one.
  On the same login, CLI 2.1.316 lists no model newer than Opus 5.5, and
  2.1.358 lists Opus 5.6 and Sonnet 5.6.
- The CLI's aliases moved with it: `default` and `opus` now run Opus 5.6,
  `sonnet` Sonnet 5.6 and `fable` Fable 5.2. Fable 5.2 is listed only as
  `fable`, no longer as `claude-fable-5-2`.
- The adapter now ends a message on all four terminal states of the CLI's
  schema, adding `discarded` and `refused` to `completed` and `cancelled`; CLI
  2.1.316 already named them.
- The adapter now reads which messages a result answers (`user_message_uuids`,
  in the SDK's types since this bump) instead of inferring it from the order of
  the reports. A message handed over mid-turn is reported `completed` just
  before its result, also in a native turn a notification started, whose
  result then ends the turn. A turn whose messages the CLI all dropped fails
  instead of staying active. Checked on the bundled CLI against a local dummy
  API: normal, steered, batched, interrupted, slash-command, compacted and
  injected native turns each name every message they took in, and a prompt
  withdrawn before it starts ends `cancelled` alone. The SDK documents that an
  interrupted or error result may name none, so the next result settles a
  message already reported `completed` whether it names it or not; such a
  message is never left for the next turn to wait on. Some error results name
  their last message only in `user_message_uuid`, which the adapter reads too,
  and a result that names only an earlier turn's messages is ignored.
- With the pair exact, the mode for a CLI that reports no lifecycle is gone: a
  quiet CLI is bounded by the 30 s held result and the 60 s wait for leftovers.
- The probe accepts only the exact pair of SDK and CLI, as Codex's does;
  `SUPPORTED_HARNESSES.md` and the compatibility pages now state that exception
  to accepting newer identities. Tests check that the floor is the pinned SDK
  and the CLI it bundles, and that the SDK still has the private stream the
  adapter reads.
- The Claude Code gate passed, last on 2026-12-27 on the final code; three
  newly called routes stay denied and are expected denials.
- Pages: [Testing guidelines](operations/testing-guidelines.md),
  [Probe and configure harnesses](requirements/probe-and-configure-harnesses.md),
  [Steer, interrupt and switch harness](requirements/steer-interrupt-and-switch-harness.md),
  [Submit turns and stream events](requirements/submit-turns-and-stream-events.md),
  [Floor-and-probe compatibility](capabilities/floor-and-probe-compatibility.md),
  its [decision](decisions/floor-and-probe-compatibility.md)
  and [Model call capture](interfaces/model-call-capture.md).

## [2026-12-26] fix | A probe says why it cannot use the harness's CLI

- `invalid_executable` and `executable_owner_mismatch` name the CLI, the
  variable that names it and the cause, without a path; `provider_incompatible`
  names an unsupported platform or a version below the floor. Before, all of
  them answered with a fixed phrase such as "invalid executable".
- Splits check the platform before they look for the CLI, and Muse Code reports
  a CLI it cannot start instead of an internal error.
- A CLI that fails when asked for its version, prints one that cannot be read,
  or fails to list its models or agents has a reason of its own, and launching a
  session names the CLI as a probe does.
- A Codex or Claude SDK that is missing or has another version than required is
  named with both versions.
- A sandbox out of processes and a working directory that cannot be entered are
  reported as such, not as a CLI that could not be started.
- An effort, model, mode or service tier the harness does not offer is named with
  the ones to choose from, and with the selected model when that model's own list
  is the limit; a failed Claude model listing says so. Cursor and Antigravity
  sessions refuse them in the same words, and Cursor's probe checks the model.
- A mode that cannot be combined with yolo names both instead of saying that the
  harness does not offer the mode.
- `tth-harness` names a provider relay that does not answer, a missing provider and
  a model without a known provider.
- A failed sign-in names the harness: "authentication of grok failed; …".
- The proxy and the split images are upgraded together: an older split sends no
  reason, so its errors stay generic.
- Pages: [Probe and configure harnesses](requirements/probe-and-configure-harnesses.md).

## [2026-12-26] fix | What a locked parent hides is not called missing, and Cursor's default model has one id

- A CLI or a working directory below a directory the harness's user cannot enter
  is reported as such instead of "not found".
- The proxy's harness switch accepts Cursor's `default` model, as the probe does:
  `advertised_model_id` maps it to `auto` on both sides.
- Codex and Claude check the platform before they import their SDK, and the six
  splits with a CLI find it through one `locate_cli`.
- The user approved (strict review round 07 of
  `fix/actionable-runtime-probe-errors`, finding 3) one exception to "no runtime
  logic in `tth-types`": the `DomainError` constructors and `require_offered`.
- Pages: [Probe and configure harnesses](requirements/probe-and-configure-harnesses.md),
  [Split services](decisions/split-services.md) and
  [Development guidelines](operations/development-guidelines.md).

## [2026-12-27] refactor | One rule for what a model offers, and one name per harness

- `tth_types.offered_settings` replaces the proxy's `providers/effort.py` and the
  `shared/effort.py` of eight splits, which nothing compared with each other.
- Errors name their harness by its `HarnessKind`, under `details.kind`, and messages
  use the name people know: "authentication of Grok failed", "the Prime Agent CLI
  failed when asked for its version", "no Codex credentials on the TalkToHarnesses
  host".
- An OpenCode turn whose model names no provider, and an OpenCode that lists no
  agents, are explained instead of reading "provider incompatible".
- Strict review round 08 of `fix/actionable-runtime-probe-errors` replaces the
  exception to "no runtime logic in `tth-types`" recorded in round 07: the rule now
  names all the logic that is there.
- Pages: [Probe and configure harnesses](requirements/probe-and-configure-harnesses.md),
  [Split services](decisions/split-services.md) and
  [Development guidelines](operations/development-guidelines.md).

## [2026-12-27] fix | One rule for the default mode, and a hung probe is named

- `tth_types.offered_settings` also decides the model and the mode
  (`validate_model`, `validate_mode`, `selected_mode`), which the proxy and seven
  splits each had their own copy of. Prime Agent takes `default`, as every other
  harness does; it refused it before.
- A probe that outlives the split's start timeout is `runtime_timeout` with reason
  `probe` and names the harness, instead of reading "protocol error". Every split
  vendors `shared/probe_deadline.py` and must carry `tests/test_probe_deadline.py`.
- Unsupported MCP servers, and a switch to a harness with no successful probe, are
  explained instead of reading "provider incompatible".
- From strict review round 09 of `fix/actionable-runtime-probe-errors`.
- Pages: [Probe and configure harnesses](requirements/probe-and-configure-harnesses.md),
  [Split services](decisions/split-services.md) and
  [Development guidelines](operations/development-guidelines.md).

## [2026-12-27] fix | A hanging start is named, and a hanging CLI ends with its children

- A session that does not start or resume within the split's start timeout is
  `runtime_timeout` with reason `start` or `resume` and names the harness, as a probe
  already did. `shared/deadline.py` (`in_time`) replaces `shared/probe_deadline.py` in
  every split, and `tests/test_deadline.py` its required test.
- `run_cli` starts a CLI in a process tree of its own and ends the whole tree when it is
  cancelled. It killed only the process it had started, so the child of a launcher held
  up a probe past its timeout. `ProcessTree.reap` now also ends a supervised process.
- An unexpected probe failure is `runtime_start_failed` instead of
  `provider_incompatible`, and the proxy logs its cause.
- From strict review round 10 of `fix/actionable-runtime-probe-errors`.
- Pages: [Probe and configure harnesses](requirements/probe-and-configure-harnesses.md),
  [Split services](decisions/split-services.md) and
  [Development guidelines](operations/development-guidelines.md).

## [2026-12-27] fix | The client waits for a probe's answer, and an unreachable MCP server is named

- `AsyncTalkToHarnessesClient.probe_harness` waits at least `PROBE_TIMEOUT_SECONDS` (180)
  when no timeout is given. It gave up after 30 seconds, before the split's 60-second limit
  could name the harness that hangs.
- An MCP server OpenCode cannot connect to is `provider_incompatible` with reason
  `mcp_server_unreachable` and its name, instead of reading "provider incompatible".
- `tth_types.offered_settings.split_provider_model` replaces the copies OpenCode, Prime
  Agent and `tth-harness` had of the `<provider>/<model>` rule.
- Each split's `service.py` probes through one `_probe_adapter`, which holds the deadline
  and the MCP check.
- The readiness monitor logs the cause of an unexpected probe failure instead of
  `provider_incompatible`.
- From strict review round 11 of `fix/actionable-runtime-probe-errors`.
- Page: [Probe and configure harnesses](requirements/probe-and-configure-harnesses.md).

## [2026-12-27] fix | A Cursor CLI that hung once no longer fails every later probe

- Cursor's shared model discovery ends when the CLI leaves a step unanswered for 45 seconds
  (`_STEP_TIMEOUT`), and with the split (`shutdown_discovery`). It had no limit, so later
  probes joined the hung one and timed out until the split restarted, and its CLI processes
  stayed. A discovery that is only slow still finishes for the next probe.
- A CLI cancelled while it is being started ends with its children, in every split
  (`spawn_in_process_tree`). asyncio killed only the launcher and then waited for a child
  that held its pipes, so a probe could outlast its timeout.
- OpenCode's cancelled-command test failed now and then because of that, and because a
  process can be reaped between opening and reading `/proc/<pid>/stat`.
- From strict review round 12 of `fix/actionable-runtime-probe-errors`.
- Page: [Probe and configure harnesses](requirements/probe-and-configure-harnesses.md).

## [2026-12-27] fix | One shared model discovery, and a CLI out of threads is the sandbox's limit

- Cursor and Antigravity share model discoveries between probes through one vendored
  `SharedDiscovery` (`runtime/discovery.py`). Each had its own copy of that logic, which
  the drift check did not compare, and Cursor's still took new discoveries while the
  split shut down.
- A CLI that starts and then fails because the sandbox has no process left for one of its
  threads is `sandbox_unavailable` with `process_limit_reached` (`names_process_limit`). It
  read as a CLI that is not signed in or does not run.
- From strict review round 13 of `fix/actionable-runtime-probe-errors`.
- Pages: [Probe and configure harnesses](requirements/probe-and-configure-harnesses.md) and
  [Split services](decisions/split-services.md).

## [2026-12-27] repair | Make the CI gates pass on master again

- On macOS, which has no `/proc/self/fd`, a relay socket below a path over the
  Unix address limit now binds through a short link to its directory; the
  runtime OS gate failed there. Linux binds as before.
- The subprocess runner's job test keeps the real Windows job handle it swaps
  out: dropped, it closed the job and killed the child before the test's
  timeout, cancel or limit. Its output-limit case flushes, since Python 3.14
  otherwise holds the output back.
- The `tth-harness` suite probes as on Linux when it runs on macOS, which the
  harness does not publish and still refuses.
- Tests that wait for a process to end no longer fail when it is reaped while
  they read its `/proc` entry.
- The proxy restart gate looks for the log line a given-up reattach writes
  since 2026-11-13.
- [Steer, interrupt and switch harness](requirements/steer-interrupt-and-switch-harness.md)
  cites the tests that replaced the two removed with the mode for a CLI that
  reports no lifecycle. Its behavior and acceptance criteria are unchanged.

## [2026-12-28] update | Health says when the process started

- `GET /api/v1/health` answers `started_at` beside `status`. A client that keeps
  the models a harness advertised can tell that they were read before an
  upgrade, which always restarts the process, and probe again. Agentbahn does.
- Pages: [HTTP and SSE API](interfaces/http-and-sse-api.md).
  Evidence: `src/talktoharnesses/django/asgi.py` (`STARTED_AT`),
  `tests/unit/django/test_api.py`.

## [2026-12-28] update | The health answer is typed

- `GET /api/v1/health` and `AsyncTalkToHarnessesClient.health()` answer a
  `HealthProjection` (`status`, optional `started_at`) in place of a dictionary
  of strings, so the schema describes the field and clients need not parse it.
  An answer without `started_at`, as from an older server, is still read.
- Pages: [HTTP and SSE API](interfaces/http-and-sse-api.md).
  Evidence: `src/talktoharnesses/domain/projections.py`,
  `tests/unit/test_client.py`, `tests/unit/django/test_api.py`.

## [2026-12-28] implement | The admin keeps its styles without TTH_DEBUG

- The repository's host serves the admin's static files itself; with
  `TTH_DEBUG` off, as in the `tth-proxy` image and Agentbahn's production
  stack, its pages had none. Updated [Deployment](operations/deployment.md).

## [2026-12-28] change | Production stack review, round 1

- Django's own handler around the host's ASGI application serves the static
  files, at `STATIC_URL`, in place of a URL route. Updated the evidence in
  [Deployment](operations/deployment.md).

## [2026-12-28] repair | Production stack review, round 4

- The baseline commit of [Deployment](operations/deployment.md) contains the
  static files handler and the test the page cites.

## [2026-12-28] repair | Workspace setup waits for merge conflicts to be resolved

- A session no longer fails with `workspace_setup_failed` in a directory whose
  `.tth/setup.sh` or dependency manifests hold merge conflict markers. The
  script is held back (`conflicted`) with the stamp left as it was, so the next
  session after the resolution runs it unless the files match that stamp.
  Agentbahn's run 529 failed this way: `uv sync` could not parse the
  conflicted `pyproject.toml` that the session was started to resolve.
- Pages: [Provision sandbox workspaces](requirements/provision-sandbox-workspaces.md)
  (intent, current behavior, gap, acceptance criteria, test evidence), from the
  approved [workspace setup merge conflicts amendment](../raw/product/workspace-setup-merge-conflicts-amendment.md).
- `Cargo.toml`, `go.mod`, `Gemfile`, `Pipfile`, `setup.py`, `setup.cfg` and
  `pnpm-workspace.yaml` now count as manifests, so setup reruns once in
  directories that hold one.
- One outer marker (`<<<<<<< ` or `>>>>>>> `) is enough, so a half-resolved
  conflict holds the script back too. The proxy's warning about a missing
  directory lock now says setup "could not take the shared directory lock",
  which is also true when the script did not run.
- Evidence: `src/talktoharnesses/remote/workspace_runner.py`
  (`conflicted_inputs`), `src/talktoharnesses/remote/sandbox_workspace.py`,
  `tests/unit/remote/test_workspace_runner.py`,
  `tests/unit/remote/test_sandbox_workspace.py`.

## [2026-12-28] implement | Use the same credential expiry check for status and preparation

[Provider status](requirements/sign-in-to-providers.md) and [sandbox preparation](requirements/project-sandbox-policies.md) now use the same local login admission rules. An expired login retains its credential source.

## [2026-12-28] repair | Classify nested logins and clarify optional credentials

[Provider sign-in](requirements/sign-in-to-providers.md) now points to the shared
admission code and documents expiry for optional kinds. The
[sandbox policy page](requirements/project-sandbox-policies.md) distinguishes
credential presence from admission.

## [2026-12-29] repair | Apply Prime Agent login requirements to host credential status

The [provider sign-in requirement](requirements/sign-in-to-providers.md)
covers Prime Agent with no login file and points to the host admission tests.

## [2026-12-29] repair | Keep a fork's session until its first prompt

- [Fork Conversations](requirements/fork-conversations.md): a fork or import
  follows its session's event stream as soon as it is committed. Before, the
  split closed the session 120 seconds after the seeding turn, and a first
  prompt sent later ended as `delivery_ambiguous`.
- [Submit Turns and Stream Events](requirements/submit-turns-and-stream-events.md):
  a turn refused with `not_found` resumes the native session and is sent once
  more, unless an earlier attempt may have reached the split.

## [2026-12-29] repair | Apply startup failure policy when replacing a lost session

- [Submit Turns and Stream Events](requirements/submit-turns-and-stream-events.md)
  uses the command startup policy during replacement, with bounded retries
  under the same claim so the resend keeps the full prompt.
- [Fork Conversations](requirements/fork-conversations.md) and
  [Export and Import Transcripts](requirements/export-and-import-transcripts.md)
  share the follow-after-commit rule. The fork test observes a second
  subscription after the seeding stream.

## [2026-12-29] repair | Settle or retry submits after a lost split session

- [Submit Turns and Stream Events](requirements/submit-turns-and-stream-events.md)
  describes recovery after a failed lifecycle write, the existing snapshot
  used on cold starts, and the separate replacement retry budget.

## [2026-12-29] repair | Retry failed replacement startup and document seeding evidence

- Updated [Submit Turns and Stream Events](requirements/submit-turns-and-stream-events.md)
  with the retry schedule for snapshot reads and conflict-safe startup failure settlement.
- Added shared seeding evidence to [Export and Import Transcripts](requirements/export-and-import-transcripts.md)
  and updated the verification date on [Fork Conversations](requirements/fork-conversations.md).

## [2026-12-29] repair | Align replacement startup retries and recovery evidence

- Documented pre-launch database retries and cited the dedicated submit-delivery
  suite in [Submit Turns and Stream Events](requirements/submit-turns-and-stream-events.md).
- Corrected the verification baseline for [Fork Conversations](requirements/fork-conversations.md).

## [2026-12-31] repair | Keep session tasks running after a fork request ends

- Documented how [imports](requirements/export-and-import-transcripts.md) and
  [forks](requirements/fork-conversations.md) keep database access after
  Django returns the HTTP response. The regression test reproduces the
  expired executor and verifies that the first turn now completes.
