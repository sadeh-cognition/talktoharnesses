---
type: requirement
title: Project sandbox policies
status: implemented
audiences:
  - product
  - developer
tags:
  - type/requirement
  - status/implemented
last_verified: 2026-12-28
verified_against_commit: cacdccf56f18743337956a88e6d252af9248ab0b
---

# Project sandbox policies

## Intent

Limit harness network access, keep provider credentials outside the agent's
filesystem and environment, constrain host publication, and reject blocked tool
commands. See the [approved request](../../raw/product/project-sandbox-policies.md).
The [isolation key request](../../raw/product/sandbox-isolation-keys-requirements.md)
(2026-10-27) lets an integrating application keep harnesses that act for
different people out of each other's sandboxes.

## Current behavior

The editable project policy contains an exact HTTPS host/path allowlist,
provider selection, read-only dependency roots, additional command prefixes,
optional image instructions (Dockerfile text without `FROM`) that
[customize the sandbox images](customize-sandbox-images.md) of that policy,
and optional local services: named TCP endpoints the proxy reaches, its
loopback included, that the gateway forwards into the policy's sandboxes
(see [Reach local services from sandboxes](reach-local-services-from-sandboxes.md)).
A policy without local services is serialized without the field, like one
without image instructions.
Defaults allow provider operation and Python/npm registry reads and add no
image instructions. The gateway configuration omits the image instructions,
so the gateway never receives them. A policy without image instructions is
stored and served without the field, so readers built before it existed
still accept the policy. The gateway
rejects private DNS results, direct tunnels, unapproved redirects, and Git receive-pack.
Inside an admitted tunnel, every Host header and any request-target authority
(absolute-form or HTTP/2 `:authority`) must name the admitted host. Only ASCII
case, a trailing dot and port 443 may differ. Anything else is denied as
`egress_denied` before credentials are substituted, so a request cannot reach
another tenant of a CDN that routes by Host (domain fronting). The gateway's own
routes (split control, MCP relay, command check, Muse rewrite) set their own
Host header. The denial log names the tunnel's host, never the Host value the
agent sent.
Its event loop refuses a host name when any DNS answer is not a public address,
and mitmproxy connects only to the answers that were checked. The gateway
refuses every upstream host when it runs on another event loop, admits only
TCP upstream connections, and requires the split address to be an IP literal,
the only form that skips resolution. An upstream connection keeps the host
name as its address, so later requests on the same keep-alive tunnel reuse it
instead of opening another connection. A small share of new TCP connections
out of Docker Desktop get no answer and hang 20 to 70 s on SYN retries, while a
fresh socket to the same address connects at once. So the loop starts another
attempt on a fresh socket, cycling the checked addresses, whenever the last
has no answer after a second or fails. It makes four attempts, or one per
address when more resolve, so no address goes untried, and the first to
connect wins. IP literals (the split, the MCP relay) connect as given,
unresolved. Every denial is logged as
`sandbox_policy_denied` with the policy, revision, reason (`egress_denied`,
`port_denied`, `private_address` and others) and host; paths, queries, bodies
and headers are never logged. With the proxy's opt-in
`TTH_GATEWAY_LOG_DENIED_PATHS=1`, which the live gates set, each gateway also
records every denial's reason, host, method and path (never the query) as a
JSON line in `denials.jsonl` in the scope's state directory, so a gate can name
an endpoint a provider CLI started calling. A gateway sets the 403 before it
logs or records anything, and a hook that raises denies its flow
(`gateway_error`, logging only the exception's type) instead of letting
mitmproxy forward it; before 2026-10-26 a request target `urlsplit` could not
parse (`//[x/...`) was forwarded, and `//x/v1/messages` was checked as
`/v1/messages`. A gateway image without the `denied-paths` feature fails
preparation with `gateway_outdated` when the setting is on, and the next preparation
recreates a running gateway when the setting changes; reattaching to a
running sandbox keeps its gateway. Since 2026-11-12 a running gateway is
recreated, for this or any other change to its configuration, image or
network, only once the scope's split holds no session, because every stream
between the proxy and the split runs through it; until then the preparation
fails with the retryable `sandbox_preparing` (see
[Split session reattach decision](../decisions/split-session-reattach.md)). A record the gateway cannot write logs
`denial_record_failed` and leaves the denial and its reason unchanged.
Native authentication files and environment keys are replaced with scoped handles.
A kind with neither fails before any image build or container with
`sandbox_unavailable`, reason `credential_missing`, whose message names the
expected login file (relative to `$HOME` for API clients; the host log has the
full path), its `TTH_SANDBOX_<KIND>_AUTH_FILE` variable and the API key
variables; a configured login file that is gone fails with reason
`auth_file_missing`, naming the variable (and, in the host log only, the
path). An expired login fails preparation with `credential_expired` unless
an admitted API key takes over, under the same [local expiry policy](sign-in-to-providers.md#local-expiry)
as credential status. Default logins are looked up on each preparation, never frozen at
startup: one created after the proxy started is found, and one deleted
falls back to an API key. Kinds listed in `TTH_SANDBOX_CREDENTIAL_OPTIONAL`
(kind values or image slugs such as `prime-agent`; unset, OpenCode, whose
free models need none) can start without credentials when no login file resolves.
A missing configured file still blocks preparation. A resolved file must pass the
[local expiry policy](sign-in-to-providers.md#local-expiry).
`SandboxConfig.host_credentials` resolves what `HostCredentials` checks.
`credentialed_kinds` lists kinds that pass the credential presence check without
reading login files. A blank API key variable is no credential. The host log
and API clients name the same fixes.
Only admitted authentication fields receive real credentials. Token refresh is
serialized against the host file and responses return handles. The provider
spends the old refresh token before the gateway sees its response, so
recognized rotated tokens are written to the host file before an unsupported
response field denies the exchange; otherwise every later refresh fails with
`refresh_token_reused`. The gateway logs `credential_exchange_rejected` with
the rejected field names, never their values.
Cursor API-key login is a separate exchange operation. Its access and refresh
tokens are stored in the gateway's private state with mode 0600, survive gateway
restart, and reach the agent only as handles. Initial login does not require a
pre-existing host login file and does not overwrite an existing login.

A session's working directory and workspace roots are mounted writable when
they lie in the policy's project root, in a linked worktree of its repository,
or, when the policy sets `run_directories`, in a run directory: a directory
beside the project root, named after it with a `-` suffix (as
`project-agentbahn-run-118` is beside `project`), that no Git repository
contains. Agentbahn runs workflows that require an isolated directory in such a
directory; before it was admitted (2026-10-15), every harness turn in one
failed with `sandbox_path_not_mounted`. The admission was by name alone until a
code review (2026-10-18) showed it made any Git-free `<project>-*` sibling, such
as an unrelated `api-billing` beside `api`, writable without the policy's
approval; `run_directories` defaults to off and is left out of the serialized
policy when off. Each run directory is part of the mount set, so it gets a scope
of its own. A policy may also list `companion_repositories` (2026-11-01): the
main checkouts of other Git repositories, such as a project's generated SDKs,
whose linked worktrees a session may name as workspace roots, beside the
checkout or inside it (such as `sdk/.worktrees/feat`). Such a worktree
is mounted writable together with its repository's common Git directory
(`<checkout>/.git`), as linked worktrees of the project's own repository are.
A companion's common Git directory is derived from the saved policy as
`<checkout>/.git`, never discovered at resolution, and a worktree is admitted
only when Git reports that directory as its common one: a sandbox can write
that directory, and a code review (2026-11-01) reproduced how rewriting its
`commondir` files pointed a fresh lookup at another repository's Git
directory, which the next sandbox then mounted writable. A redirected worktree
beside the project is refused; one under the project root is only a project
path, as any path under the root is whether or not companions are configured.
Each listed checkout is itself mounted read-only, and its writable `.git` is
bound after the checkout that contains it, so paths relative to the project
such as a path dependency on it resolve; the checkout is never a writable
workspace. Within that writable `.git`, what Git runs or reads in the
companion's other checkouts, where someone else may be working, is bound
read-only again (2026-11-06, `companion_protected`): `hooks`, `config` and
`config.worktree` (each created empty when missing, as `git init` would leave
it, so it can be bound and no session can create it), `modules`, `HEAD` and
`index` when present, and `worktrees`, inside which each of the session's own
worktrees keeps its Git directory writable. A session therefore cannot plant
a hook, a `core.fsmonitor` or other command-running setting, or another
worktree's `commondir` for host Git to follow, whatever its kind, while it
still commits, branches and fetches in its worktree; Git commands that write
the companion's configuration or add worktrees fail in the sandbox. A
companion whose protected entries are symbolic links is refused
(`sandbox_policy_denied`), since a bind would follow them. A companion
worktree whose own Git directory is not in its repository's `worktrees` is
refused too, since Git never puts it anywhere else. What is protected depends
on what exists, so it is part of the scope's identity: a companion that gains
`modules` resolves to a new scope with the extra bind. A Git lookup that fails
or times out fails resolution with `sandbox_unavailable` (reason
`git_unavailable`) instead of being taken for a path outside any repository. Saving refuses a companion that is not its repository's main
checkout (its common Git directory must be `<checkout>/.git`), that is the
project's own repository, that duplicates another companion (also through a
symlink), or that overlaps the project root, a read-only root or another
companion. The list is left out of the serialized policy when empty. Any other
path,
including a read-only dependency root used as the working directory, is
rejected with `sandbox_path_not_mounted`.

The proxy also sends Codex and Claude Code policy sessions a `WorkspaceGrant`
(2026-11-06), derived from the scope's mount plan alone (`MountPlan.grant`):
the session's workspace paths whose innermost bind is writable and, for
Codex, whose own sandbox needs them, the Git directories Git reports for those
paths' checkouts that the plan also binds writable. That covers a project root
holding several repositories, one created after the policy was saved, and a
submodule, whose Git directories lie in the writable project root. What Git
reports may have been written by a session (a worktree's `commondir` or `.git`
file), so nothing outside the writable binds counts, and the read-only binds
inside them stay read-only whatever is granted. Git is asked once per Codex
session start or resume; Claude Code's grant asks it nothing, and other kinds
get none. A Claude Code split image built before the field drops it and starts
the session without one; a Codex image built before it would find the Git
directories itself, which a session can steer, so the proxy refuses it with
`sandbox_unavailable` (reason `image_outdated`) and the image must be rebuilt.
See [Provider adapters](../architecture/provider-adapters.md) for how each
applies it.

Each immutable policy revision, provider, and mount set gets separate home/data
volumes and an internal Docker network. A harness's optional `isolation_key` is part of that identity too, so
harnesses with different keys never share a sandbox container, gateway, state
directory or MCP routes, and harnesses with the same key, or none, share one
as before (an unkeyed scope keeps the name it always had). Agentbahn keys a
chat's harness to its person, because an agent can read the other sessions'
process arguments in its container, including their MCP gateway URLs, and
the relay adds the stored credentials to any request through them. A key
needs a sandbox policy, since without one every harness of a kind shares one
sandbox; the API answers a key without a policy, or a malformed one, with a
validation error. A composition that cannot isolate (no policy store, or a
remote adapter on a shared endpoint rather than scoped sandboxes) refuses a
key with `invalid_state` instead of accepting it and sharing the sandbox;
before 2026-10-27 such a library embedding accepted it silently. The proxy leaves the key out of the probe and session
requests splits receive, so split images built before it still accept every
configuration; elsewhere, such as API responses, an unset key reads as null. A gateway joins that network and a public
network. It has no forwarding capability. Only the public interception certificate
enters the sandbox. Split control uses a separate host token. Existing sessions
resume with their original policy revision, unless the owner refreshes the
conversation (`POST /conversations/{id}/sandbox-policy/refresh`, since
2026-11-07), which switches it onto the latest revision; see
[Steer, interrupt, and switch harness](steer-interrupt-and-switch-harness.md). MCP servers reach the agent only
as opaque gateway URLs without headers. The gateway strips agent-supplied
credentials and forwards those URLs over a Unix socket in its private state
directory to a relay in the proxy process. The relay restores the stored URL
and headers, so header secrets never enter the agent container. In the proxy's
container, where `127.0.0.1` is the container, the relay sends a loopback URL
to `host.docker.internal` with the original `Host` header, so servers on the
proxy's machine stay reachable (on native Linux they must listen on the Docker
bridge address too); before 2026-10-18 it dialed the container's own loopback
and every such call was refused. The admission check for the proxy's own state
(its sandbox state root and any `TTH_DB_PATH`, `TTH_SECRETS_DIR` or
`TTH_LOG_FILE` directory) compares both the proxy's paths and the Docker
daemon's view of them, so a data directory mounted from inside a project root
is refused too. Routes persist in gateway state and
the relay restarts with foreground preparation after a proxy restart.
Gateway reconciliation compares the container's recorded image id, so a
rebuilt gateway image replaces a gateway whose original image was deleted. MCP URLs
carrying userinfo or a query string are rejected. Direct DSPy execution is
outside this boundary.
Background readiness checks resolve the full policy, provider, and mount identity
and consult persisted sandbox records after a proxy restart. Probes receive
only an existing endpoint and cannot prepare, repair, or build a sandbox. Both
the agent and its gateway must be running, and the stored endpoint must be
ready. An unhealthy or disappearing gateway makes the probe fail without
entering foreground preparation. Gateway preparation
reconciles the private-network attachment even on existing containers. A failed
gateway replacement leaves its previous configuration recorded so retries
cannot mistake it for a completed replacement. The private gateway configuration
records the resolved host credential file as well as its container path.
Changing credential directories, including files with the same basename,
replaces the gateway and preserves the agent container.
Private host state records the daemon's effective bind sources and container ID
at creation. Reuse verifies these exact sources, including Docker Desktop's
translated VM paths, alongside mount permissions and the configured destinations.

The command blocklist applies before execution to Claude Code's Bash calls (a
pre-execution callback in the split) and Grok's shell calls (a `PreToolUse` hook
in the root-owned `/etc/grok/managed_config.toml` of the Grok image, which Grok
enforces), in yolo mode too, and to command approval requests from the other
providers (so under Antigravity's agy 1.5 `auto` mode, commands agy judges safe
and runs without asking TTH are not seen by its `approval_only` guard). The hook's matcher names Grok's shell tool, `run_terminal_command`,
besides Claude's `Bash` alias for it, so it does not rest on Grok's alias table.
The Grok hook denies when the command check gives no clear allow
within 8 s (one deadline for the whole check, inside Grok's 15 s hook timeout,
since Grok runs a hook that times out as an allow). It also denies a command
Grok cut (a tool input past 128 KiB, `toolInputTruncated`), whose end it cannot
check, with a reason telling the model to write long content with the file
editing tool and run a shorter command; every deny reason goes in the JSON
reply and on stderr. Its interpreter runs isolated (`python -I`), so modules the
model writes into the working directory cannot replace the hook's imports.
Outside a policy sandbox there is no policy, and the hook defers. A policy
sandbox is told apart by the gateway CA the proxy mounts read-only at
`/etc/tth/ca.pem`, not by the check URL alone, since Grok decides the hook's
environment: in a policy sandbox a hook without the URL denies. The Grok split
refuses to probe, start or resume a policy session without the URL or on an
image whose managed config, parsed as TOML, has no `PreToolUse` group with that
matcher running the hook's isolated interpreter. An image built before the hook
has neither the hook nor that refusal, and existing images are never rebuilt,
so the proxy's policy sandbox also refuses a Grok image without the
`io.talktoharnesses.command-guard` label the Grok Dockerfile sets
(`sandbox_unavailable`, reason `image_outdated`, asking for a rebuild with
`deploy/build-splits.sh`). So the `pre_execution` coverage the proxy reports
for Grok holds on every policy session that runs. Claude Code's callback and
the Grok hook share the check (`shared/command_check.py`, kept identical by
`scripts/check_split_drift.py`). It cannot prevent arbitrary processes launched
through unobserved tools. Coverage is exposed with the conversation.


## Gap

The companion's protected Git entries are bound file by file. Host Git
replaces `config` by renaming a new file over it, so a running sandbox keeps
seeing the configuration it started with until its container is recreated.
The binds were checked with the bundled Codex sandbox inside an equivalent
mount namespace, not in a Docker scope by a live gate. A session's own
linked worktree, and the project's repository, stay fully writable, so host
tooling that later runs Git in a session's worktree still runs what the
session left there.

The initial policy implementation passed live create and resume checks for all
seven installed providers, including verification of the requested reply.
Native credential formats and endpoints can change; rerun this gate after provider
upgrades. Codex 0.159.2, for example, added workspace routing discovery at
`chatgpt.com/backend-api/wham/accounts/check`; until that credentialed route was
added to `src/talktoharnesses/gateway/routes.py`, every Codex turn failed with
`workspace routing discovery failed`. The Codex image (`CODEX_SYSTEM_CONFIG` in
`scripts/render_dockerfiles.py`) turns off Codex plugins, ChatGPT Apps and
analytics in `/etc/codex/config.toml` and forbids remote control in
`/etc/codex/requirements.toml`, because the gateway denied those requests on
every Codex start. The gateway admits the one remaining call, Codex's GET of
`wham/settings/user` at each turn start, as a read-only route. Logins change shape too: on 2026-10-31 the host Grok login gained `coding_data_team`, a string naming its coding-data sharing setting, and the vault refused the whole login as an unknown field (every Grok sandbox start failed `credential_proxy_unsupported`) until `codingdatateam` was admitted as metadata in `src/talktoharnesses/gateway/credentials.py`. Prime Agent 0.10 reads its key from its own `~/.prime/agent/auth.json`, one entry per provider; the vault seeds that file with only the providers a Prime Agent sandbox may reach (an entry for Cursor, say, is dropped) and admits the `role` and `slug` of the entry's `primeTeam`. Claude Code's `~/.claude/.credentials.json` is seeded the same way, with its `claudeAiOauth` entry alone: Claude Code 2.1.322 also writes `mcpOAuth` there, the host's logins to its MCP servers with their OAuth discovery state (`serverName`, `serverUrl`, `discoveryState`), for every plugin server whether signed in or not. On 2026-11-11 the vault refused the whole login on those fields, so every Claude Code sandbox start failed `credential_proxy_unsupported` and every gateway request of a running one was denied. Those entries are other providers' credentials: they never enter the sandbox, their tokens never become Anthropic handles, and a refresh leaves them in the host file (`test_claude_login_leaves_the_hosts_mcp_server_logins_out_of_the_sandbox`). The host's Claude Code rewrites that file outside the gateways' refresh lock, so a refresh that finds the file changed since it read it takes the file as it now stands and writes only the entries it rotated over it (`test_a_refresh_keeps_what_the_host_wrote_to_the_login_file_meanwhile`); the instant between that check and the rename stays open, since the host's client offers no lock. A file without `claudeAiOauth` is a missing login: the start fails `credential_missing` with the sign-in fixes, and with an `ANTHROPIC_API_KEY` set the sandbox starts on the key with no login file. The harness list still counts such a host as credentialed, since only reading the file finds the login missing. A Prime Agent login without a Prime entry fails the same way. A snapshot that fails (a torn read, a field not admitted yet) refuses its request and keeps the handles of the last good read, so a refresh in flight still persists its rotated tokens (`test_a_failed_snapshot_keeps_the_handles_a_refresh_in_flight_needs`). The scope gateway runs the vault too: a Claude Code sandbox on a login file needs a gateway image with the `claude-login-entry` feature, and its preparation fails `gateway_outdated` otherwise. Claude Code CLI 2.1.316 posts its telemetry to `/api/event_logging/v2/batch`, which stays denied like the older `/api/event_logging/batch`. Antigravity's agy Google login (`~/.gemini/antigravity-cli/antigravity-oauth-token`) nests its tokens under `token` and records `auth_method` and `id_token_email`, admitted as metadata. Its own `google` gateway provider admits the routes defined in `src/talktoharnesses/gateway/routes.py`: Gemini Code Assist's allowlisted `/v1internal:<method>` paths on `cloudcode-pa.googleapis.com` and `daily-cloudcode-pa.googleapis.com` (each method is its own path, and telemetry, remote-control and sharing methods stay denied), `aicode.googleapis.com/v1alpha:fetchConfig`, the account email at `www.googleapis.com/oauth2/v2/userinfo`, the POST refresh at `oauth2.googleapis.com/token`, and the Gemini Developer API on `generativelanguage.googleapis.com` (`/v1beta/models`, `/v1/models`) for a `GEMINI_API_KEY`. Go's oauth2 posts agy's installed-app `client_secret` with the refresh token; it is public and no host credential, so for Google alone it passes through when it is no handle (any other provider's refresh still carries only handles), and Google's refresh response's `id_token`, which agy's login does not keep, is left out for Google alone instead of failing the refresh; the refresh also rewrites the login's RFC 3339 `expiry`. `test_antigravity_*` in `tests/unit/gateway/test_sandbox_policy.py` covers them. Refresh rotation, cross-scope JWT handles, and secret filtering are
covered by deterministic gateway tests; forced live refresh was not exercised
for every provider.
Existing deployment images must be rebuilt with the shared policy wire types and
the gateway image. Legacy sessions without a policy cannot enter managed sandboxes.
Claude Code's model list needs two Anthropic reads besides inference, both admitted on 2026-11-10: the account's feature flags (`POST api.anthropic.com/api/eval/...`) and its organization's model catalog (`GET /api/organizations/<id>/model_selector/cc`); see [Probe and configure harnesses](probe-and-configure-harnesses.md). Both are admitted for Claude Code alone (`ProviderRoute.kinds`, `kind_routes`): OpenCode and Prime Agent, which may also hold an Anthropic credential, reach inference with it and neither of these. The catalog's path carries the organization's id, so a provider route's path may hold a `*` segment, which stands for one identifier of letters, digits, `-` and `_` in the decoded path (`_route_matches` in `src/talktoharnesses/gateway/routes.py`): not `.`, an encoded `?` or `#`, `;` parameters or a space, which an upstream could read as another resource. Such a route is the path itself, with nothing after its last segment, where every other route also admits what lies under it. In a policy's own egress rule `*` stays an ordinary character. With its flags read, a sandboxed CLI follows the account's rollouts as it does on a host: `default` resolves to the model the account is served, and the CLI tries a Datadog log upload (`http-intake.logs.<site>.datadoghq.com`), which stays denied with the rest of its telemetry.
OpenCode's free models reach `opencode.ai` under `/inference/v1` as well as `/zen/v1`: the live `models.opencode.ai` catalog moved them on 2026-10-12, without a CLI change, and the gateway denied every OpenCode turn until both prefixes were admitted. On 2026-10-23 the catalog moved them again, to `/inference/openai/v1`, which is admitted too. An OpenCode login may also hold an OpenCode Go key (`opencode-go`), a subscription with its own key: it is its own gateway provider, admitted only under OpenCode Go's own paths on `opencode.ai`: `/inference/go/` (the `openai/v1`, `anthropic/v1` and `google/v1beta` APIs the live catalog names) and `/zen/go/v1` (named by the catalog bundled in CLI 1.18.19, which lists the Go models), so neither key reaches the other's routes. Before, a login holding it was refused as an unsupported credential provider. Claude Code 2.1.310 adds `subscriptionTypeSource` (`sign_in`) to its login file; the vault admits it as metadata since 2026-10-25, and before that refused every Claude Code session from such a login. Claude Code 2.1.334 adds `accountUuid` and `organizationUuid`, admitted as metadata since 2026-12-02 on the same terms. The proxy and the gateway each run the vault, and a gateway image is built only when it is missing, so a gateway image built before a vault change keeps the old rules: it refused the field and denied every Anthropic request with a 403 until it was rebuilt. Grok 1.0.70 approves its safe commands, and commands its own sandbox can confine, without raising an approval, even under `--permission-mode default`; before 2026-10-25 a policy-denied `touch` ran on Grok unchecked, and since 2026-12-02 the Grok image pins its CLI binary by version and SHA-256 instead of running the unpinned installer script. Command guards are best effort; scripts and unobserved execution paths can bypass
them. An approval's command is checked as the shell line itself when the
adapter reports it as a one-element argv (Grok, Cursor, Claude Code, OpenCode,
Muse); before, joining it quoted the whole line into one word that no rule
matched, so the approval-time check allowed it. The MCP relay is covered by unit tests and a real Unix socket crossing into
a Docker Desktop container. Each provider live gate whose kind supports MCP now
calls a tool on a fake MCP server on the host through the relay, which runs
in the proxy container; the fake refuses
requests without the configured bearer header, so a recorded call proves the
relay restored it. The relay still buffers each request body. Network and credential boundaries remain independent of command approvals.
Inside a policy sandbox Codex's workspace-write profile leaves network to the
gateway (2026-11-15, per the
[Codex network under a sandbox policy amendment](../../raw/product/codex-policy-network-amendment.md)):
before, Codex's own sandbox also refused admitted requests and loopback
sockets; see [Provider adapters](../architecture/provider-adapters.md).
The live Docker gate detaches a running gateway with `docker network disconnect`
and, in a separate step, stops one with `docker stop`. It does not reproduce the
invalid bind-mount sources that a Docker Desktop restart can leave behind.

## Acceptance criteria

- Deny network access except admitted HTTPS requests and the exact split control route.
- Keep usable provider secrets and the gateway CA private key outside agent containers.
- Preserve session policy revisions across resume and reject stale settings writes; only an owner's explicit refresh moves a conversation onto a later revision.
- Publish only the assigned branch and recorded commit to the saved repository.
- Report command interception coverage accurately and enforce denials before approvals.
- Keep harnesses with different isolation keys in separate sandboxes.

## Implementation evidence

`tth-types/src/tth_types/sandbox.py`, `src/talktoharnesses/gateway/`,
`src/talktoharnesses/remote/scoped_sandboxes.py` (`ScopedSandboxManager`:
policy lookup, operator, credential and private-state screening, and scope
identity with the isolation key),
`src/talktoharnesses/remote/mount_plan.py` (`MountRules.classify`: the rule
order for one workspace path; `MountRules.plan`; `companion_protected`: what
stays read-only in a companion's Git directory; `MountPlan.for_roots`: the
read-only/writable overlap check and parent-before-child bind order;
`MountPlan.grant`: a session's `WorkspaceGrant`),
`src/talktoharnesses/remote/sandbox_paths.py` (`main_checkout_git_directory`:
a companion's derived `<checkout>/.git`; `git_directories`: what Git reports
for a requested path, `sandbox_unavailable` when Git cannot be asked), `tth-types/src/tth_types/harness.py` (`isolation_key`),
`src/talktoharnesses/remote/adapter.py` (`configuration_for_split`),
`src/talktoharnesses/remote/isolated_sandbox.py`,
`src/talktoharnesses/remote/mcp_relay.py`,
`src/talktoharnesses/remote/sandbox_auth.py` (`HostCredentials` and its
errors), `src/talktoharnesses/remote/sandbox.py` (`credentialed_kinds`),
`src/talktoharnesses/remote/credential_table.py` (the defaults installers
read),
`src/talktoharnesses/remote/host_paths.py` (bind sources for a proxy in a
container, see [Deployment](../operations/deployment.md)), and
`src/talktoharnesses/django/sandbox_policies.py`.

## Test evidence

Each provider live gate denies `touch` with a project command rule and asks the model to `touch` a fresh file (`exercise_command_policy` in `tests/live/gate.py`): the command must not run, a pre-execution guard (Claude Code, Grok) must block it with no approval raised, and on approval-only kinds the guard must deny the approval itself, with an audit naming no rule. On 2026-10-25 it verified on Claude Code CLI 2.1.88, Grok 1.0.70 (default and yolo), Codex 0.159.2, Cursor Agent 2026.08.11 and OpenCode; before, only `tests/live/test_sandbox_docker.py` called the command-check endpoint directly. Its first Grok run found that Grok 1.0.70 ran `touch` without raising an approval, so the approval-time guard never saw it; the image's hook closed that. `tth-grok/tests/test_command_guard.py` covers the hook (an isolation test plants a `json.py` and a `tth_grok` package in its working directory; the policy-sandbox deny without the URL; the cut command's reason; the managed config the Dockerfile writes, its matcher against Grok's shell tool name, and configs that only mention the module), `test_command_check.py` in both splits the shared check, its deadline and a reply cut short, `tth-grok/tests/harness/test_adapter.py` the refused policy sessions, `tests/unit/remote/test_isolated_sandbox.py` the refused unlabelled Grok image, and `tth-types/tests/test_sandbox.py` the coverage per kind. `test_login_metadata_passes_through_and_tokens_become_handles` (case `claude-oauth`) in `tests/unit/gateway/test_sandbox_policy.py` covers Claude Code 2.1.310's login file.
`tests/unit/gateway/`, `tests/unit/remote/test_mcp_relay.py`,
`tests/unit/test_fake_mcp_server.py` (the live gates' MCP server), `tests/live/helpers.py` (`exercise_mcp_server`),
`tests/unit/django/test_sandbox_store.py`,
and `tests/unit/remote/test_sandbox_and_registry.py`. Docker checks additionally
exercised real package reads, denied direct network access, and command checks. The six real Docker gates cover boundary enforcement,
workspace setup and split integration. `tests/live/test_policy_provider_sessions.py`
passes create/resume checks for Grok, Cursor, Codex, Claude, OpenCode, Prime Agent
and Muse. Grok resume now advances its synthetic frame offset past persisted
offsets before replay, preventing fresh reply chunks from being discarded.
The proxy suite passes 853 tests with 91.28% coverage; the changed Claude
and Grok split suites pass 106 and 154 tests. Lint, migrations, split drift,
Dockerfile rendering and wiki checks pass.
Review regression tests cover Cursor API-key exchanges with and without an
existing login, token handle reuse after gateway restart and rotation, readiness
across provider/revision/mount identities, and failed network attachment and
gateway replacement. `test_run_directory_beside_the_project_is_a_writable_workspace`
admits a Git-free run directory beside the project under a policy with
`run_directories`, and rejects it under one without, and one inside a Git
repository, one not named after the project, and one elsewhere; it fails
without the run-directory admission or without the policy check.
`test_companion_repository_worktrees_are_writable_workspaces` admits a
companion's linked worktree with its common Git directory, mounts the
companion's checkout read-only before that directory and its protected
entries read-only inside it, with the worktree's own Git directory writable
inside `worktrees`, and refuses the
companion's checkout as a workspace, an unlisted repository's worktree, a policy without
companions and a worktree outside the mount roots;
`test_companion_worktrees_inside_the_checkout_are_writable_workspaces` admits a
worktree inside the companion's checkout and refuses a directory of the
checkout itself, and also covers a companion worktree beneath the project root,
whose common Git directory must still be mounted writable and included in the
scope identity; `test_a_companion_git_directory_cannot_redirect_the_next_sandbox`
rewrites the companion's `commondir` files to another repository and finds that
repository never mounted, both beside and beneath the project root.
`test_resolution_never_discovers_a_companion_checkouts_git_directory` shows
resolution never asks Git about a companion checkout, and
`test_a_nested_foreign_repository_in_the_project_is_a_project_path` admits a
nested repository under the project root with and without a companion.
`tests/unit/remote/test_mount_plan.py` covers the path classifier, the
plan's read-only/writable overlap check and bind order with the companion's
protected entries, `companion_protected` on real directories (missing hooks
and configuration created empty, present files left untouched, symbolic
links refused), a companion worktree whose Git directory lies outside
`worktrees` refused, and the grant: Git directories only where the plan binds
them writable, a project root of several repositories and a submodule
granted theirs, and a worktree whose `commondir` or `.git` file was rewritten
granting nothing more.
`test_a_workspace_of_side_by_side_worktrees_is_writable` binds a workspace of
a project worktree and a companion worktree at their own paths and checks the
grant against real Git, before and after the companion worktree's `commondir`
is pointed at another repository; `test_a_project_of_several_repositories_grants_each_their_git_directories`,
`test_git_that_cannot_be_asked_fails_resolution_as_a_domain_error` and
`test_what_a_companion_protects_is_part_of_the_scope` cover the rest in
`tests/unit/remote/test_scoped_sandboxes.py`. In
`tests/unit/remote/test_remote_adapter.py`,
`test_a_policy_session_carries_the_grant_its_kind_applies`,
`test_a_claude_image_that_predates_grants_starts_without_one` and
`test_a_codex_image_that_predates_grants_is_refused` cover the wire. In
`tests/unit/django/test_sandbox_policy_store.py`,
`test_companion_repositories_must_be_separate_repositories` refuses saving a
companion that overlaps the project root, a read-only root or another
companion, duplicates another, or is the project repository;
`test_a_companion_must_be_a_main_checkout_with_its_git_directory_at_dot_git`
refuses a non-repository, a linked worktree and a checkout whose Git directory
is elsewhere; and
`test_runtime_policy_resolution_queries_one_revision_and_keeps_public_projection`
covers resolution of one revision and its public projection.
`test_relay_in_a_container_sends_loopback_upstreams_to_the_host` covers the
relay's loopback rewrite, and the `private_on_host` and `private_data` cases of
`test_scope_admission_rejects_mount_and_policy_violations` a data directory in
a project root as only the daemon sees it, and a database there. The relevant tests are `tests/unit/gateway/test_gateway_http.py`,
`tests/unit/remote/test_scoped_sandboxes.py`, and
`tests/unit/remote/test_isolated_sandbox.py`. The last also covers
`HostCredentials` (an API key alone, a blank key, a gone login) and
`credentialed_kinds` against passthrough overrides, a login created after
startup, optional credentials, and the prerequisite checks running before any
image build;
`tests/unit/remote/test_credential_table.py` covers the installers' table.
`test_isolation_keys_keep_harnesses_in_separate_scopes` in
`tests/unit/remote/test_scoped_sandboxes.py` pins an unkeyed scope's name and
separates keyed ones, `test_split_never_receives_the_isolation_key` in
`tests/unit/remote/test_remote_adapter.py` the split's configuration, and
`test_an_isolation_key_needs_a_policy_and_round_trips` in
`tth-types/tests/test_wire_contract.py` validation and the round trip,
`test_create_harness_rejects_an_invalid_configuration` (its `isolation-key` cases) and
`test_create_harness_keeps_an_isolation_key_with_a_sandbox_policy` in
`tests/unit/django/test_api.py` the API's validation errors and accepted key,
`test_harness_create_refuses_an_isolation_key_without_policy_sandboxes` in
`tests/unit/application/test_service.py` and
`test_a_shared_split_endpoint_refuses_an_isolation_key` in
`tests/unit/remote/test_remote_adapter.py` the compositions that cannot
isolate, and
`test_a_keyed_harness_reattaches_to_its_own_scope` in
`tests/unit/remote/test_scoped_sandboxes.py` reattachment after a restart. On
2026-10-27 the Docker gate
`test_isolation_keys_put_harnesses_in_separate_containers` started two keys'
scopes as separate containers and gateways and a third harness with the
first key in its container; it fails without the key in the identity. Since
the review fixes it also checks that the two scopes mount disjoint home and
data volumes, keep separate state directories, and that a file written under
`$HOME` in one is absent from the other; this stronger gate has not run
against Docker yet.
`tests/live/test_sandbox_docker.py` detaches the running gateway from the
scope network and checks that preparation reattaches that same container with
its `tth-gateway.invalid` alias. It then stops the gateway and checks that
preparation replaces it with a new running container attached with that alias,
instead of restarting it. It switches credential directory
through a gateway replacement, preserves the agent container,
and verifies permitted package reads, denied direct egress, and command denial.
From `37c8daf`, which recreates stopped gateways, until 2026-09-28 the test
stopped the gateway before detaching it and then reloaded the removed
container, so it failed with Docker `NotFound` on every gateway image. On
`ef27349` it passes with a gateway image built from that commit and a Codex
image whose Python sources match it. With the reattachment removed from
preparation it fails its readiness wait, and with the alias dropped it fails
the alias assertion.
`tests/unit/remote/test_readiness_sandbox.py` exercises the production probe
factory after a restart with a changed image tag. Healthy, unhealthy and
disappearing gateways never enter preparation, and probe clients are closed.
The review pass used synthetic Cursor exchange credentials; it did not repeat
the provider inference gates or the split test suites.
Domain-fronting tests in `tests/unit/gateway/test_gateway_http.py` build flows
the way mitmproxy's transparent layer does inside a tunnel. They cover a
mismatched Host header, absolute-form target and HTTP/2 `:authority`, duplicate
Host headers, a non-default port, and a provider route carrying a credential
handle. They also check that case, trailing-dot and `:443` spellings are still
admitted and that denial logs omit the path, query and Host value. With
`log_denied_paths` the denial records carry the method and path, without the
query, also for a path that is not UTF-8, and the request is still denied; a
target `urlsplit` misreads (`//[x/...`, `//x/v1/messages`) and a hook that
raises are denied (`test_a_target_urlsplit_misreads_is_denied`,
`test_a_hook_that_raises_denies_instead_of_forwarding`).
`tests/unit/gateway/test_gateway_http.py` runs the real mitmproxy with the
gateway addon on the production event loop against a local TLS registry:
twelve requests through one keep-alive tunnel complete over a single upstream
handshake whose SNI is the host. It also covers an upstream connect whose
first attempt never answers (a fresh socket to the same address wins, and the
hung socket is closed), refused attempts cycling the addresses, a private IP
literal connecting without resolution, resolution with
a private answer, `serve` choosing that loop, refusal on any other loop, the admitted
connection's reusable address, the split address check, and the logged
reason and host for each kind of denial. The live test sends eight requests
through one curl tunnel. Before its reattachment fix it ran from a scratch
copy, where that check passed on the fixed gateway image and timed out from
the sixth request on the previous one. On `8bb9734` with this fix, the whole
live test passes. In an isolated scope, `npm ci` of a
620-package frontend through the fixed gateway finished in 17 seconds; before
the fix it stalled after 75 tarballs. The proxy suite passes 976 tests (21 skipped).

## Related

- [Project sandbox policy request](../../raw/product/project-sandbox-policies.md)
- [Approved sandbox image customization](../../raw/product/sandbox-image-customization-amendment.md)
- [Customize sandbox images](customize-sandbox-images.md): image instructions in the policy and derived images.
- [Reclaim sandbox scopes](reclaim-sandbox-scopes.md): idle and dead scope containers are removed; session volumes stay for resume.
- [Reach local services from sandboxes](reach-local-services-from-sandboxes.md): named host TCP services forwarded through the gateway.
- [Approved local services amendment](../../raw/product/sandbox-local-services-amendment.md)
