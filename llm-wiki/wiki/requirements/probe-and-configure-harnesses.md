---
type: requirement
title: Probe and Configure Harnesses
status: implemented
audiences:
  - product
  - developer
tags:
  - type/requirement
  - capability/adapters
  - status/implemented
last_verified: 2026-12-26
verified_against_commit: 435f78639c83909295220563285ba1a099688fda
sources:
  - raw/product/readme.md
  - raw/product/snappy-chat-approved-plan.md
  - raw/product/tth-owned-harness-executable-discovery-requirements.md
  - raw/product/split-service-runtime-ownership.md
  - raw/product/on-demand-sandbox-provisioning.md
  - raw/product/harness-mcp-servers-requirements.md
  - raw/product/harness-mcp-servers-muse-amendment.md
  - raw/product/antigravity-harness-support.md
  - raw/product/harness-service-tiers-requirements.md
  - raw/engineering/adr-0007-floor-and-probe-compatibility.md
---

# Probe and Configure Harnesses

## Intent

An owner can create a named harness of a supported kind, store its configuration, probe the configured split against its packaged floor, and read advertised models, modes, efforts, service tiers, and capability flags.

## Current behavior

`POST /harnesses` persists an owner-owned `HarnessInstance` with kind, working directory, workspace roots, optional model, mode, effort, and yolo, an optional `isolation_key` that keeps the harness out of other keys' sandboxes and needs a sandbox policy (see [Project sandbox policies](project-sandbox-policies.md)), and optional `mcp_servers`: streamable HTTP MCP servers (unique short name, absolute `http(s)` URL, optional headers) that supporting splits attach to every new and resumed session. Claude Code passes them as the Agent SDK `mcp_servers` option, Cursor and Grok as ACP `mcpServers` on `session/new` and `session/load`, Antigravity as ACP `mcpServers` on `session/new` and `session/resume`, Codex as `mcp_servers.<name>` config overrides, and Muse Code through a private per-host `XDG_CONFIG_HOME` whose `settings.json` merges the servers into `mcp_servers` in Muse's `streamable_http` shape and links the host's `auth.json` and `trust.json` (created at spawn, removed on close, per the [Muse amendment](../../raw/product/harness-mcp-servers-muse-amendment.md)); OpenCode registers each server through its server API (`POST /mcp`) after the server spawns, on start and resume, and fails with `provider_incompatible` unless OpenCode reports it connected; Prime Agent fails probe, start, and resume with `provider_incompatible` when any server is configured. Each split publishes `supports_mcp_servers` in its capability flags. For a proxy-managed sandbox the `RemoteHarnessAdapter` rewrites loopback server URLs to the sandbox host gateway before probe and session requests cross to the split, leaving the stored configuration untouched. A policy sandbox instead receives credential-free gateway URLs that a host relay maps back to the stored URL and headers (see [Project sandbox policies](project-sandbox-policies.md)). The create body and domain configuration reject executable paths. The proxy constructs a `RemoteHarnessAdapter` for every kind and spawns the kind's Docker sandbox on demand when its endpoint is first resolved: a missing image is built locally from the repository's per-kind build context, and the spawned sandbox is recorded in the proxy database (kind, container, image, port, base URL, split token, status) so a restarted proxy reattaches with the persisted token. There is no per-kind enablement configuration and no in-process provider fallback. While a build or boot is still in progress a request fails with the retryable `sandbox_preparing`; unrecoverable sandbox failures surface as `sandbox_unavailable` with a fixed-vocabulary actionable message. The split owns CLI or SDK discovery, provider authentication, compatibility data, and process supervision. `POST /harnesses/{id}/probe` returns `HarnessProbeProjection` including `VersionAdvisory`. Identities below the split-owned floor or on unpublished platforms fail with `provider_incompatible`. Models and efforts come from the live split. OpenCode lists them with `opencode models --verbose --refresh`: without the refresh, a fresh home (every new sandbox) listed the catalog bundled in the CLI, while its turns used the live catalog fetched afterwards, so before 2026-10-24 the probe advertised retired model ids (1.18.19: `deepseek-v4-flash`) and missed current ones (`deepseek-v4.1-flash`). A refresh that cannot reach the catalog still lists the bundled one. Since 2026-10-25 capabilities also carry `providers`, the providers a harness routes its models to (id and optional label), and each model names its `provider`; every model's provider must be listed, which constructing, deserializing and `model_copy` all check. OpenCode reports each model's `providerID` (else the model id's prefix; a model id without both a provider and a model part fails with `provider_incompatible`) and names each provider the way OpenCode does: `provider.<id>.name` from the config `opencode debug config` resolves for the working directory (run beside `opencode agent list`), else the name in the catalog it lists models from. That catalog is `OPENCODE_MODELS_PATH` whenever it is set (an empty one means the bundled catalog), else `models.json` in its cache directory, a relative path resolving in the working directory as it does for OpenCode. The split parses the ~6 MB catalog off its event loop and again only when the file's mtime or size changes; a read that fails twice, as one mid-rewrite by a running server can, keeps the names last parsed. Names are labels only, so an unreadable config or catalog leaves providers unnamed rather than failing the probe, and the bundled catalog (no catalog file) names none. 1.18.19 calls `opencode` OpenCode and `opencode-go` OpenCode Go, and the OpenCode live gate requires the probe to label `opencode` OpenCode. Other kinds report no providers. The wire models forbid unknown fields, so a reader built against an earlier `tth-types` (a proxy or split image, or an agentbahn image) rejects capabilities and models carrying the new fields, and a proxy rolled back past this change cannot read OpenCode probe rows stored after it until the harness is probed again: the proxy, split images and agentbahn are upgraded together. Each kind advertises the modes it applies: Claude Code `default`, `acceptEdits` and `plan` as the CLI's permission mode (`bypassPermissions` stays `yolo`); Codex `read_only`, `workspace_write` and `full_access` as its sandbox level; Cursor and Antigravity the values of the session's ACP `mode` config option (none on agy 1.4.12; `default`, `accept-edits`, `auto` and `plan` on agy 1.5.14); OpenCode the selectable primary agents `opencode agent list` reports, without its own hidden `compaction`, `summary` and `title` agents. Claude Code enforces `plan` in its PreToolUse hook, which otherwise forces every tool through the broker and so skips the CLI's own plan check: any tool but its read and question tools is denied without asking, `ExitPlanMode` included, because the harness's mode is its configuration. Grok, Muse Code, agy 1.4.12 and Prime Agent (which refused `default` too before 2026-12-27) reject any mode but `default` at probe, start and resume; Codex, Cursor, OpenCode and agy 1.5.14 reject an unadvertised mode. Before, no kind advertised modes, so `GET /harnesses/{id}/modes` returned nothing, and Claude Code, Grok and Muse ignored a configured mode while `session_started` reported it. Switch validation accepts `default` although no kind advertises it. Cursor accepts `model-id[key=value,...]` selectors. `yolo` is fixed at creation. Historical stored JSON containing `executable_path` fails validation and must be recreated.

Since 2026-10-28 a client need not hold a request open through a sandbox's
preparation, which after a policy change builds an image and starts a sandbox
for minutes. `POST /harnesses/{id}/sandbox/prepare` (202) begins preparing the
harness's sandbox, as its first probe or turn would, and answers at once with
its `SandboxStatus`; `GET /harnesses/{id}/sandbox` reads it: `preparing` while
the preparation runs, `failed` with the error when the latest one failed or
the configuration cannot have a sandbox (its policy, mounts or paths),
`ready` for a ready, running sandbox, `stopped` otherwise (its next use
prepares it), and `unsandboxed` without policy sandboxes. A probe or turn
meanwhile joins the same preparation, and the next one replaces a failure.
The status is this process's: a preparation another proxy process runs reads
as `stopped` until it is ready. Agentbahn uses them for its chats and after a
Sandbox settings save.

Muse Code is available as `muse` with a Linux floor of `1.0.3-R2198.1`.
Probe compares the numeric R-build identity, verifies MSP v1 and durable sessions,
and queries the live model catalog. Mode and effort lists are empty; `default` is the only mode it accepts.

Since 2026-11-03 a harness may name a provider service tier
(`service_tier`), per the
[service tier requirements](../../raw/product/harness-service-tiers-requirements.md).
Capabilities advertise tiers as efforts are advertised: each model's
`service_tiers` (id, label, description; null inherits the harness-wide
`service_tiers`, empty means none) and a harness-wide list. Codex lists each
model's `serviceTiers` from the app-server model list, today `priority`
labelled Fast on every model, and its harness-wide tiers are the default
model's. A listed tier without an id is skipped with a warning rather than
failing the probe of every Codex harness. A model whose catalog default
(`defaultServiceTier`) is not the standard tier advertises it as
`default_service_tier` and also offers the standard tier, Codex's `default`
(labelled Standard), so a harness can still choose standard speed; Codex
documents `default` as standard speed for a turn's tier, and no live run has
yet started a thread on it. Codex passes the tier as `serviceTier` when it
starts and resumes a thread, so every turn runs on it; a harness naming no
tier, or an empty one (stored as none), leaves Codex on the model's catalog
default. A thread on a tier refuses, with `provider_incompatible` before the
turn starts, a per-turn model the probe lists without that tier, and a resume
whose recorded session model lacks it resumes on the configured model. Other
kinds advertise none. Splits check efforts in their probes; the proxy checks
the tier against the configured model's advertised tiers for every kind in
the remote adapter's probe, which every harness probe and launch passes
through, and against the stored probe before a switch, failing with
`provider_incompatible`. The conversation snapshot publishes the binding's
tier. The proxy leaves an unset tier out of split requests, so earlier split
images keep working until a harness names one; capabilities and models now
always carry the new fields, so readers built against an earlier `tth-types`
(such as an agentbahn image) must be upgraded with the proxy.

Antigravity is available as `antigravity` with a Linux floor of `agy` 1.4.12,
per the [Antigravity harness support source](../../raw/product/antigravity-harness-support.md).
Probe parses `agy --version`, verifies the ACP v1 identity
(`Antigravity ACP Server`) and session loading, and opens one prompt-free ACP
session that lists the `model` option's values, each with its own
`thought_level` efforts, and the `mode` option's values as its modes. agy
1.4.12 advertises no modes, so `default` is the only mode it accepts; 1.5.14
advertises `default`, `accept-edits`, `auto` and `plan`. An unadvertised
model, mode or effort fails the probe.

Claude Code advertises the models its CLI lists (`get_server_info`), each
alias labelled with the version it resolves to, and on a login nothing else.
The CLI names the models none of its aliases resolves to, such as
`claude-opus-5-5` on CLI 2.1.358 (whose `opus` is Opus 5.6 and `fable` Fable
5.2), only from the model catalog its organization is served
(`GET /api/organizations/<id>/model_selector/cc`), and reads that catalog only
when the account's feature flags (`POST /api/eval/sdk-*`) turn it on. The
gateway admits both since 2026-11-10, for Claude Code alone (see
[Project sandbox policies](project-sandbox-policies.md)); before, a sandboxed
CLI listed only its built-in aliases (`default`, `opus`, `fable`, `sonnet`,
`haiku`), and for one day (2026-11-09) the probe appended the Anthropic Models
API's list (`GET /v1/models`) instead. In a home the CLI has not run in before,
it takes three sessions to list the catalog: the first reads the login's
account, the second that account's flags (the first reads the flags before it
knows the account, and is told the catalog is off), and the third the catalog.
The first two read in the background, and a session closed at once never
finishes, so the first probe of a split process runs two sessions kept open for
2 s each and reports the list of a third (about 5 s more, once per process;
0.5 s was too short in a sandbox and 1 s enough). The probes a new process
receives together wait for the first one's sessions instead of each running its
own. A list that names a catalog model (an id starting `claude-`; the built-in
models are aliases) ends them for the process; one that names none has the next
probe run them again, up to three times per process, so a CLI whose reads took
longer than 2 s is given more time and a login whose flags leave the catalog
off, which lists the CLI's built-in models, stops paying for them. An API key
(`ANTHROPIC_API_KEY`) has no organization and so no catalog: its probe is one
session, followed by the models the key may use per the Anthropic Models API
(`GET /v1/models`, already a gateway route) that the CLI names neither by id
nor through an alias's `resolvedModel`; that read is best effort, and when it
fails the CLI's list stands. The served catalog also decides what `default`
resolves to. A session model the CLI does not list is passed to it as is.

Since 2026-11-17 a session start launches the harness twice, not three times. The proxy probes a configuration (`POST /v1/probe`) and records the launch, then creates the session (`POST /v1/sessions`), whose adapter must be probed before it starts; each probe launched the harness. The probe endpoint keeps the adapter it probed, and its capabilities, under a `probe_id` it returns (`ProbeResponse.probe_id`); the proxy's adapter that made the probe sends it back once with the session create that follows (`CreateSessionRequest.probe_id`), and the split goes on with that adapter instead of probing a new one. A probe is kept for 60 seconds and handed over once (`ProbeHandoff`, the vendored `shared/probe_handoff.py`); a create that names no probe, or one unknown, taken or expired, probes as before, and a split image that returns no probe id is sent none. A probe no create follows (readiness, a capabilities refresh) is dropped when it expires. Every probe through the endpoint launches the harness, so capability and model discovery is never served from memory. Muse's and OpenCode's own 60-second caches, which existed for this double probe, are gone: each probe through the endpoint pays its cost again, Muse's `muse --version` and throwaway `muse serve`, OpenCode's `opencode agent list` and `opencode debug config` (about a second, run together). That cost falls on background readiness probes and an explicit re-probe, which should see an edited project config at once, not on a session start, so the caches were not brought back. The change takes effect when the split images are rebuilt. An earlier version of this branch matched the session create to a remembered probe by its whole configuration through an ambient flag (`RecentProbes`, `reusing_recent_probe`), and fell back to a second probe whenever the two configurations' JSON differed.

Since 2026-12-26 a probe that cannot use the harness's CLI says why. A split
whose platform its floor does not list fails with `provider_incompatible` before
it looks for the CLI or imports the SDK, since installing one would not help. After
that, a CLI that is missing, is in a directory the harness's user cannot enter, is not
an executable file, or cannot be started fails with
`invalid_executable`, and one that belongs to another user with
`executable_owner_mismatch`. The split names the cause in `details.reason`, with
the CLI's command, the `TALKTOHARNESSES_<KIND>_EXECUTABLE` variable and whether
that variable named the CLI in use; `public_message` words the reason
from a fixed vocabulary and never shows a path. The wording says "where the
harness runs", because that is a sandbox or the host depending on the backend.
Launching a session checks the CLI again and names it in the same way. A CLI that
runs but fails when asked for its version, prints one the split cannot read, or
fails to list its models or agents is `provider_incompatible` with a reason of its
own; its output stays in the log. So is a Codex or Claude SDK that is missing, or that,
or whose bundled CLI, has another version than the split is pinned to, and the message
names both versions; one
whose version is missing reads as a CLI whose version cannot be read. An
effort, model, mode or service tier the harness does not offer is
`provider_incompatible` too, and the message names the value and, when they are
few, the ones to choose from. An effort or service tier that the selected model's
own list rules out names that model and says that another one may be chosen; one
that the harness-wide list rules out does not, since another model would not help.
A Codex turn on a model without the harness's service tier is refused in the same
way, and so are a model, mode, effort or model parameter that a Cursor or
Antigravity session does not list. Cursor's probe checks the configured model too; the probe and a harness switch both take
`default` for the model that Cursor lists as `auto` (`advertised_model_id`). No mode, an
empty one and `default` all mean the harness's own default (`selected_mode`), for the
proxy and every split.
A value the harness offers but not together with another setting, such as a Claude
mode with yolo, names both. `tth-harness` says when the provider relay does not
answer, when no provider is configured to supply a model, and when a model does
not name a provider it knows; OpenCode and Prime Agent say so too when a turn's model names no provider. A harness that supports no MCP servers
says to remove them, an MCP server OpenCode cannot connect to is named, and a switch to a
harness without a successful probe says to probe it first. A probe that does not end within the split's start timeout, as when the CLI hangs,
is `runtime_timeout` with reason `probe` and names the harness, and so is a session that
does not start or resume within it, with reason `start` or `resume` (`in_time`, the
vendored `shared/deadline.py`); before 2026-12-27 they read "protocol error". The timeout
also ends what a hanging CLI started itself (`ProcessTree.reap`), also when it comes while
the CLI is still being started (`spawn_in_process_tree`). Cursor and Antigravity
share one model discovery between probes (`SharedDiscovery`, the vendored
`runtime/discovery.py`), which outlives a probe that timed out and ends with the split. A hung one
ends by itself, so that the next probe starts a new one: Antigravity's after 45 seconds in
all (`_DISCOVERY_TIMEOUT`), Cursor's once the CLI leaves one step unanswered that long
(`_STEP_TIMEOUT`), since it asks for each model in turn and may be only slow. Before
2026-12-27 Cursor's ended only with the split. The client's
`probe_harness` waits longer than the proxy does for the sandbox and the split together
(`PROBE_TIMEOUT_SECONDS`), so the split's message reaches it; before 2026-12-27 it gave up
after 30 seconds with none. A probe that fails in a
way nothing foresaw, such as a split's reply the proxy cannot read, is
`runtime_start_failed`, which points to the server's log, where its cause is. Messages
call a harness by the name people know it by, such as "Prime Agent". A failed sign-in names the harness. A model or agent list the split cannot parse still reads "provider incompatible". A
sandbox with no process left to start the CLI, for a thread of a CLI asked for its version, models or agents
(`names_process_limit`), or to list Claude's models, is `sandbox_unavailable` with
`process_limit_reached`, and a working directory the harness cannot enter, or that a
directory above it hides, is
`working_directory_not_found`, worded as one that cannot be entered: neither is a
fault of the CLI.

## Gap

No gap remains against the documented floor-and-probe contract.

## Acceptance criteria

- Creating a harness stores kind, working directory, workspace roots, optional model, mode, effort, service tier, yolo, and MCP servers without an executable path or invented CLI flags.
- Codex advertises each model's service tiers; a harness naming a tier its model does not advertise fails with `provider_incompatible`, and Codex threads start and resume on the named tier.
- MCP servers accept only absolute `http(s)` URLs with unique names; supporting splits attach them in the provider-native shape, unsupported splits fail with `provider_incompatible`, and loopback URLs reach a managed sandbox rewritten to its host gateway.
- HTTP, direct domain construction, and stored configuration reject `executable_path`.
- Every kind resolves through a proxy-managed Docker sandbox spawned on demand, with the image built locally when missing.
- Spawned sandboxes are recorded in the proxy database, and a restarted proxy reattaches to running containers using the persisted split token.
- Requests during sandbox preparation fail with the retryable `sandbox_preparing`; sandbox failures surface actionable `sandbox_unavailable` messages.
- A Codex probe whose process could not list its models fails with `runtime_start_failed`, not `provider_incompatible`; one the sandbox's pids limit refused a process or thread fails with `sandbox_unavailable` (reason `process_limit_reached`), whose message names the limit and the concurrent sessions behind it.
- Process-bound splits resolve their executable from the split environment override or conventional name on the split's PATH.
- Claude Code advertises the models its CLI lists, which in a sandbox include the account's served model catalog from the first probe on.
- Probe rejects identities older than the floor or on unpublished platforms.
- Probe accepts newer identities and reports an advisory vs `latest_verified`.
- Capabilities, models, and modes endpoints return the last probed or freshly probed values.
- Missing split dependencies and malformed version output fail closed.

## Implementation evidence

- `tth-muse/src/tth_muse/harness/` (Muse Code MSP integration)
- `tth-antigravity/src/tth_antigravity/harness/probe.py` (Antigravity version and ACP discovery)
- `tth-claude/src/tth_claude/harness/probe.py` (`_account_models`, `_names_catalog_model`, `_discover_models`, `_with_api_key_models`, `_api_key_models`), `src/talktoharnesses/gateway/routes.py` (`PROVIDER_ROUTES`, `ProviderRoute.kinds`, `kind_routes`, `_route_matches`)

- `src/talktoharnesses/application/service.py` (`create_harness`, `probe_harness`, `get_harness_capabilities`, `get_harness_models`, `get_harness_modes`)
- `src/talktoharnesses/remote/registry.py` (`build_remote_adapter_registry`)
- `src/talktoharnesses/remote/sandbox.py` (`SandboxConfig`, `SandboxManager.endpoint`, `start_preparing`, `status`), `src/talktoharnesses/remote/scoped_sandboxes.py` (`ScopedSandboxManager.status`, `prepare`), `src/talktoharnesses/application/service.py` (`get_harness_sandbox`, `prepare_harness_sandbox`), `src/talktoharnesses/client.py` (`get_harness_sandbox`, `prepare_harness_sandbox`), `tth-types/src/tth_types/sandbox.py` (`SandboxStatus`)
- `tth-*/src/tth_*/harness/probe.py`
- `src/talktoharnesses/runtime/manager.py` (`_plan_launch`)
- `src/talktoharnesses/domain/models.py` (`HarnessConfiguration`)
- `tth-types/src/tth_types/harness.py` (`HarnessProviderInfo`, `HarnessModelInfo.provider`, `HarnessCapabilities.providers` and its provider check)
- `tth-opencode/src/tth_opencode/harness/probe.py` (`_configured_provider_names`, `_catalog_path`, `_read_catalog_names`)
- `tth-*/src/tth_*/harness/compatibility.py`
- `tth-*/src/tth_*/shared/paths.py` (`resolve_kind_executable`, `naming_executable`; the splits that start a CLI), `tth-*/src/tth_*/shared/directories.py` (`resolve_directory`), `tth-*/src/tth_*/shared/compatibility.py` (`assert_supported_platform`, `reject_below_floor`, `version_unreadable`), `shared/sdk.py` of `tth-codex` and `tth-claude` (`require_version`, `sdk_missing`), `tth-*/src/tth_*/shared/cli_command.py` (`locate_cli`, `run_cli`, `cli_version`), `tth-types/src/tth_types/enums.py` (`ExecutableReason`, `IncompatibleReason`, `DirectoryReason`, `TimeoutReason`, `HarnessSetting`), `tth-*/src/tth_*/shared/deadline.py` (`in_time`), `tth-*/src/tth_*/shared/process_tree.py` (`ProcessTree.reap`), `runtime/discovery.py` of `tth-cursor` and `tth-antigravity` (`SharedDiscovery`), `tth-types/src/tth_types/mcp.py` (`require_mcp_servers_supported`), `tth-types/src/tth_types/errors.py` (`incompatible`, which every explained `provider_incompatible` is made with, `require_offered`, `unsupported_setting`, `conflicting_settings`, `process_limit_error`), `tth-types/src/tth_types/public_messages.py` (`public_message`)
- `tth-*/src/tth_*/data/compatibility/*.json`
- `src/talktoharnesses/django/api/routes.py`
- `tth-types/src/tth_types/harness.py` (`HarnessServiceTierInfo`, `HarnessModelInfo.service_tiers`, `HarnessModelInfo.default_service_tier`, `HarnessCapabilities.service_tiers`, `HarnessConfiguration.service_tier`), `tth-types/src/tth_types/offered_settings.py` (`selected_mode`, `advertised_model_id`, `validate_model`, `validate_mode`, `effective_efforts`, `validate_effort`, `effective_service_tiers`, `validate_service_tier`), `src/talktoharnesses/remote/adapter.py` (`RemoteHarnessAdapter.probe`), `src/talktoharnesses/application/service.py` (`create_harness`, `_validate_switch_target`), `tth-codex/src/tth_codex/harness/probe.py` (`_service_tiers`, `_catalog_default_tier`), `tth-codex/src/tth_codex/harness/adapter.py` (`BrokerAsyncCodex.thread_start`, `thread_resume`, `CodexAdapter._listed_tiers`)
- `shared/probe_handoff.py` (`ProbeHandoff`, `PROBE_HANDOFF_SECONDS`), the same file in every split; `probe` and `create_session` (`_probes`) in every split's `service.py`; `tth-types/src/tth_types/split_api.py` (`ProbeResponse.probe_id`, `CreateSessionRequest.probe_id`); `src/talktoharnesses/remote/adapter.py` (`RemoteHarnessAdapter.probe`, `_create_session`)

## Test evidence

- `tth-muse/tests/test_muse.py`
- `tests/live/test_muse_sandbox_live.py`

- `tests/unit/remote/test_sandbox_and_registry.py` (`test_start_preparing_returns_at_once_and_status_follows_it`, `test_status_reports_the_latest_preparations_failure_until_one_succeeds`)
- `tests/unit/remote/test_scoped_sandboxes.py` (`test_status_and_prepare_go_to_the_configurations_scope`), `tests/unit/application/test_service.py` (`test_harness_sandbox_reads_and_prepares_through_the_sandbox_layer`), `tests/unit/test_client.py`, `tests/e2e/test_phase5_api_gate.py`
- `tth-*/tests/harness/test_probe.py`
- `tth-claude/tests/harness/test_probe.py` (`test_bundled_cli_probe_success_and_import_edges`, `test_the_first_probe_of_a_process_gives_the_cli_sessions_to_read_its_account`, `test_a_cli_that_read_too_slowly_gets_its_sessions_again_on_the_next_probe`, `test_an_account_with_no_catalog_stops_paying_for_the_sessions`, `test_probes_that_arrive_together_share_one_run_of_the_sessions`, `test_an_api_key_lists_its_models_api_models_after_one_cli_session`), `tests/unit/gateway/test_sandbox_policy.py` (`test_claude_reaches_its_feature_flags_and_its_organizations_model_catalog`)
- `tth-opencode/tests/harness/test_probe.py` (`test_probe_lists_models_from_a_refreshed_catalog`)
- `tth-opencode/tests/harness/test_probe.py` (`test_probe_names_each_model_provider_from_config_then_the_catalog`, `test_opencode_models_path_replaces_the_cached_catalog`, `test_a_relative_cache_home_resolves_in_the_working_directory`, `test_the_catalog_is_parsed_again_only_when_it_changes`, `test_an_unreadable_catalog_keeps_the_names_last_parsed`)
- `tth-types/tests/test_wire_contract.py` (`test_capabilities_list_every_provider_their_models_name`)
- `tth-*/tests/harness/test_compatibility.py`
- `tth-*/tests/runtime/test_paths.py`
- `tth-types/tests/test_public_messages.py`, `tests/unit/django/test_api_errors.py` (`test_an_unusable_executable_is_an_actionable_409_without_its_path`), `tth-*/tests/harness/test_probe.py` (`test_an_unsupported_platform_is_named_before_a_missing_cli`), `tth-muse/tests/test_muse.py` (`test_a_cli_that_cannot_be_started_is_named`), `tth-*/tests/harness/test_probe.py` (`test_a_cli_without_a_usable_version_is_explained`), `tth-*/tests/test_process_bound.py` (`test_spawn_names_the_cli_it_cannot_launch`), `tth-opencode/tests/test_cli_command.py`, `tth-cursor/tests/test_discovery.py`, `tth-antigravity/tests/test_discovery.py`, `tth-opencode/tests/runtime/test_paths.py` (`test_a_refused_fork_is_the_process_limit_not_the_cli`, `test_resolve_directory_refuses_one_it_cannot_enter`, `test_what_a_locked_parent_hides_is_not_called_missing`), `tth-codex/tests/harness/test_compatibility.py` (`test_another_version_names_the_package_and_the_required_one`), `tth-claude/tests/harness/test_compatibility.py` (`test_any_other_pair_names_what_is_installed_and_required`), `tth-codex/tests/harness/test_probe.py` and `tth-claude/tests/harness/test_probe.py` (`test_a_missing_sdk_is_explained`, `test_an_unsupported_platform_is_named_before_a_missing_sdk`), `tth-claude/tests/harness/test_probe.py` (`test_a_failed_discovery_is_explained`), `tth-harness/tests/test_harness_refusals.py`, `tth-*/tests/test_deadline.py`, `tests/unit/application/test_service.py` (`test_an_unexpected_probe_failure_is_logged_and_sends_the_client_to_the_log`), `tth-types/tests/test_mcp.py` (`test_require_mcp_servers_supported_rejects_unsupported_kind`), `tests/unit/application/test_switch_harness.py` (`test_switch_target_requires_successful_probe`), `tth-prime-agent/tests/harness/test_probe.py` (`test_probe_accepts_version_on_stderr_and_the_default_mode`), `tth-cursor/tests/harness/test_adapter.py` (`test_unsupported_parameter_value_fails`), `tth-types/tests/test_offered_settings.py` (`test_a_refused_effort_names_the_model_only_when_its_own_list_is_the_limit`), `tth-opencode/tests/harness/test_probe.py` (`test_a_failed_or_empty_agent_list_is_not_called_a_model_list`)
- `tests/unit/django/test_api.py` (`test_create_harness_rejects_an_invalid_configuration`, case `executable-path`)
- `tests/unit/django/test_sandbox_store.py`
- `tests/live/test_*_sandbox_live.py` (`tests/live/test_opencode_sandbox_live.py` requires a labelled `opencode` provider)
- `tests/test_render_supported.py`
- `tth-types/tests/test_offered_settings.py`, `tests/unit/remote/test_remote_adapter.py` (`test_probe_refuses_a_tier_the_model_does_not_offer`), `tests/unit/django/test_api.py` (`test_create_harness_configuration_round_trip`, case `service-tier`), `tth-codex/tests/harness/test_probe.py` (`test_probe_advertises_each_models_service_tiers`, `test_codex_model_discovery_skips_a_tier_without_an_id`, `test_a_non_standard_catalog_default_tier_also_offers_standard`), `tth-codex/tests/harness/test_adapter.py` (`test_start_and_resume_run_on_the_configured_service_tier`, `test_a_turn_model_without_the_threads_tier_is_refused_up_front`, `test_resume_skips_a_recorded_model_without_the_threads_tier`), `tth-codex/tests/harness/test_broker_client.py`
- `tth-claude/tests/test_probe_handoff.py`, the same file in every split (a probe then a create naming it launches once; a create naming a taken probe or none probes; a kept probe expires), required by `scripts/check_split_drift.py`; `test_a_session_create_hands_back_the_probe_made_before_it_once` in `tests/unit/remote/test_remote_adapter.py`; `test_every_probe_inspects_the_host` in `tth-muse/tests/test_adapter_resilience.py`, `test_every_probe_lists_the_agents_of_its_directory` in `tth-opencode/tests/harness/test_probe.py`

## Related

- [Unified harness adapters](../capabilities/unified-harness-adapters.md)
- [Floor-and-probe compatibility](../capabilities/floor-and-probe-compatibility.md)
- [Floor-and-probe compatibility decision](../decisions/floor-and-probe-compatibility.md)
- [README product source](../../raw/product/readme.md)
- [Approved executable-discovery requirements](../../raw/product/tth-owned-harness-executable-discovery-requirements.md)
- [Approved split runtime ownership](../../raw/product/split-service-runtime-ownership.md)
- [Approved on-demand sandbox provisioning](../../raw/product/on-demand-sandbox-provisioning.md)
- [Approved service tier requirements](../../raw/product/harness-service-tiers-requirements.md)
