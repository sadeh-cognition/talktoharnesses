# Deploying talktoharnesses (tth-proxy) with split services

The `talktoharnesses` package is now **tth-proxy**: it owns the client-facing
API, persistence, auth, and orchestration. Each immutable project policy revision,
provider, and writable mount set gets an internal Docker network, a split
container, separate home/data volumes, and a credential gateway. Host provider
credentials stay in the gateway; the split receives scoped handles.

| Kind | Directory / image |
|---|---|
| grok | `tth-grok` |
| cursor | `tth-cursor` |
| codex | `tth-codex` |
| claude | `tth-claude` |
| opencode | `tth-opencode` |
| prime_agent | `tth-prime-agent` |
| muse | `tth-muse` |
| antigravity | `tth-antigravity` |

All eight expose the identical HTTP+SSE API defined by the shared
[`tth-types`](../tth-types) package (`tth_types.split_api`).

## Building the split images

```sh
deploy/build-splits.sh                 # all eight in parallel, tag "latest"
deploy/build-splits.sh v1 claude muse  # some kinds, custom tag
```

The script wraps `docker buildx bake` (`docker-bake.hcl` at the repo root, one
matrix target per kind), which builds the requested kinds concurrently and
always builds `tth-policy-gateway` with the same tag. Both the proxy and
gateway require Python 3.12 or newer. Every
`tth-<kind>/Dockerfile` and `.dockerignore` is rendered from one template by
`scripts/render_dockerfiles.py` (the static gate runs it with `--check`), so
edit the template, not the generated files. The shared instructions come first
and nothing per-kind is set above them, so BuildKit reuses the apt, service-user
and uv layers across the splits that take the same branch (plain, Node, Cursor's
extra packages). Images embed the harness CLI (owned by the build UID/GID so the
split's executable-ownership check passes), install the locked Python
dependencies with `uv sync --frozen` into a **root-owned** `/opt/tth/venv`, and
run `/opt/tth/venv/bin/python -m uvicorn tth_<kind>.asgi:application` on
container port 8010. That venv is the service's alone: it is not on `PATH`,
not writable by the service user, and no `UV_*` variable in the image points at
it, so an agent running `uv sync`, `uv run` or `pip` in a mounted project gets
uv's ordinary behaviour (a `.venv` in the project) and cannot replace the
runtime that serves `/v1/health`. The per-kind layers are ordered by change
frequency (locked dependencies, tth-types, service source), so a source edit
rebuilds only the last thin layer. The `uv sync` steps use a throwaway uv
cache, never a BuildKit cache mount: policy image instructions (see
[Custom sandbox images](#custom-sandbox-images)) build on the same BuildKit,
and nothing they leave behind may reach a harness image. A rebuild after a
`uv.lock` change downloads the locked dependencies again.

Every image also ships the agent-facing toolchain: `uv`, Node 22 with `npm`,
and `corepack` (so `pnpm` and `yarn` resolve on first use). See
[Toolchains and caches](#toolchains-and-caches) for where their downloads go.

Pre-building is an optimization, not a requirement: the proxy builds a missing
`tth-<kind>` image itself on the first request for that kind (editable/repo
installs only — a wheel install has no build contexts on disk and fails with
`sandbox_unavailable` until the image is pre-built). To try an image without
touching a running sandbox, build it under a custom tag: the proxy replaces a
kind's container on its next preparation once a new image carries `latest`.

## Running the proxy

Unless [sandboxes are off](#running-without-sandboxes), the proxy runs in its
image, `tth-proxy` (`deploy/proxy.Dockerfile`), and
creates the sandboxes beside itself on the host's Docker daemon. On one machine,
`deploy/run-proxy.sh` (`make backend`) builds the image from this tree and starts
it with the mounts and variables of
[Running the proxy in a container](#running-the-proxy-in-a-container); Compose
bundles such as Agentbahn's run the same image. Managed project isolation
requires a Linux Docker host.

Before upgrading, apply the proxy migrations and rebuild all split images plus
the gateway. Agentbahn must use the matching TTH and `tth-types` changes and run
its migrations as well. Existing conversations without a policy fail closed;
create a new harness/conversation bound to a project policy. Existing bound
conversations retain their original revision, while new ones use the latest.
Publication is disabled until an Agentbahn project administrator saves its
remote in the Sandbox settings.

Save a policy with `PUT /api/v1/sandbox-policies/{uuid}` using `policy` and
`expected_revision` (zero for creation). Read it with `GET` at the same route.
The authenticated owner controls revisions. Set the returned `ref` on the
harness configuration's `sandbox_policy` field. Concurrent stale saves fail.
Agentbahn's project Sandbox settings handle this lifecycle.

`ScopedSandboxManager` records scope identities in `talktoharnesses_sandbox`
and reuses compatible containers across proxy restarts. The split exposes no
host port. With `TTH_GATEWAY_NETWORK` set, as the proxy container needs, the
gateway publishes nothing and the proxy reaches it by container name. Unset,
the gateway publishes an ephemeral loopback port for host control instead; only
the proxy the unit and end-to-end tests start in their own process uses it.
Startup/builds can return `sandbox_preparing`; retry shortly.

`TTH_SANDBOX_MOUNT_ROOTS` (default `$HOME/dev`) limits which host paths policies
may mount. Each scope mounts only its project, admitted linked worktrees and
Git common directory, plus explicitly declared read-only dependencies. Paths
keep their host locations. Gateway state and host credential paths cannot be
mounted into agents.

Tuning environment:

- `TTH_SANDBOX_MOUNT_ROOTS`: colon-separated operator-approved mount roots.
- `TTH_GATEWAY_NETWORK`: name of an existing Docker network the proxy is
  attached to. Each scope gateway joins it (besides its internal scope
  network) without publishing a host port, and the proxy uses
  `http://<scope>-gateway:8080/split` for the split and its health checks.
  A missing network fails preparation with `sandbox_unavailable`, reason
  `gateway_network_missing`, before any image build or container. Unset keeps
  the loopback port, for a proxy outside a container (the in-process tests).
- `TTH_GATEWAY_LOG_DENIED_PATHS=1`: each scope gateway also records every
  denial, with its method and path but never its query, as one JSON object a
  line (`{"reason", "host", "method", "path"}`) in `denials.jsonl` in the
  scope's state directory. Its log line still names only the host. Off by
  default, since a path can carry arbitrary text and the file grows with every
  denial; the live gates turn it on to name an endpoint a provider CLI started
  calling. It needs a gateway image with the `denied-paths` feature (preparation
  fails `gateway_outdated` otherwise), and the next preparation recreates a
  running gateway when the setting changes; reattaching keeps it. Only
  Antigravity sandboxes need a gateway image with the `kind-antigravity`
  feature; their preparation fails with `gateway_outdated` otherwise. Claude
  Code sandboxes that run on a login file need the `claude-login-entry`
  feature the same way (an older gateway refuses a login file that also holds
  the host's MCP server logins). The
  gateway never reads a policy's `providers`, so sandboxes of earlier kinds
  keep working on older gateway images even when the policy lists Antigravity.
  See [deployment guidance](../llm-wiki/wiki/operations/deployment.md).
- `TTH_HOST_PATH_MAP`: where the Docker daemon finds the proxy's paths, for
  the bind mounts TTH asks it to create (projects, read-only roots, the
  scope state directory and CA certificate, the credential directory). A JSON
  object of `{"<path in the proxy>": "<path the daemon binds>"}`; the longest
  matching prefix wins, whole path components only, and other paths pass
  unchanged (unlike the detected map, which refuses them). `{}` turns
  translation off. Unset, a proxy in a container reads
  its own bind mounts through the Docker API (see
  [Running the proxy in a container](#running-the-proxy-in-a-container)); the
  in-process tests' proxy uses its paths as they are.
- `TTH_SANDBOX_IMAGE_TAG`: tag shared by split and gateway images.
- `TTH_SANDBOX_PIDS_LIMIT`: processes and threads one harness sandbox may run,
  shared by all its sessions (default 2048, every kind). Harness CLIs run tens
  of threads per session, so raise it when many sessions share a sandbox and
  fail to start with "could not start another process or thread". A sandbox
  created with another limit is recreated once it holds no sessions.
- `TTH_SANDBOX_STATE_DIR`: private gateway state, default
  `$HOME/.local/state/talktoharnesses/sandboxes`; keep it outside project mounts.
- `TTH_SANDBOX_ENV_<KIND>`: host credential environment variable names. Values
  become provider-scoped handles in the agent. This is not arbitrary environment
  passthrough. The existing operator-only `TTH_SPLIT_ADAPTER_FACTORY` test hook
  remains available.
- `TTH_SANDBOX_<KIND>_AUTH_FILE`: host native credential file. Conventional
  defaults are `.grok/auth.json`, `.config/cursor/auth.json`,
  `.codex/auth.json`, `.claude/.credentials.json`,
  `.local/share/opencode/auth.json`, `.prime/agent/auth.json`, `.config/muse/auth.json`,
  and `.gemini/antigravity-cli/antigravity-oauth-token` (agy's Google login;
  `GEMINI_API_KEY` is Antigravity's API key fallback).
  Log in on the host, or sign the kind in through the API (below); do not log
  in inside agent containers. Unsupported native
  secret formats fail with `credential_proxy_unsupported`. A kind with neither
  a credential file nor one of its API key variables fails with
  `sandbox_unavailable`, reason `credential_missing`, whose message names the
  expected file (relative to the proxy's `$HOME`; the host log has the full
  path), the `TTH_SANDBOX_<KIND>_AUTH_FILE` variable and the API key
  variables. Credential admission runs before any image build and again before
  creating the sandbox. Default
  logins are looked up on each preparation: one created after the proxy
  started is found without a restart, and after a logout an API key that is
  set takes over. A configured auth file (the variable set) that does not
  exist fails with reason `auth_file_missing`, naming the variable (the host
  log adds the path), and is logged at startup. An expired login fails sandbox
  preparation with `credential_expired` unless an admitted API key takes over.
  Credential status uses the same [local expiry policy](../llm-wiki/wiki/requirements/sign-in-to-providers.md#local-expiry).
- `TTH_SANDBOX_CREDENTIAL_OPTIONAL`: comma-separated kinds (such as
  `opencode,muse`; kind values or the image slugs `credential_table` prints,
  so `prime-agent` and `prime_agent` both work) whose sandboxes can start without
  host credentials when no login file resolves, for a free model or a provider
  the project configures itself. Unset, it is `opencode`, whose free models need none; set it, even
  blank, to change that. A missing configured auth file still blocks
  preparation. A resolved file must pass the
  [local expiry policy](../llm-wiki/wiki/requirements/sign-in-to-providers.md#local-expiry).
  An unknown kind fails startup. Installers read these
  defaults from `python -m talktoharnesses.remote.credential_table`, one
  `kind|auth file variable|login under $HOME|API key variables` line per kind,
  which runs in the proxy image without Django settings.

The gateway substitutes credentials only on admitted provider authentication
fields, rotates host refresh tokens under a file lock, verifies upstream TLS,
and denies private DNS results, arbitrary tunnels and Git receive-pack. The
sandbox cannot bypass it with direct network access. Muse uses its configurable
API URL to reach a fixed private reverse proxy because its native inference
transport does not trust the interception CA; the upstream origin remains fixed
and verified.

Each denial appears in the scope gateway's log (`docker logs
<scope>-gateway`) as `sandbox_policy_denied` with the policy id, revision,
reason and host. `egress_denied` means the host is not allowed, `port_denied`
an allowed host reached other than over HTTPS on port 443, and
`private_address` an allowed host whose DNS answers include a non-public
address. Paths, query strings, bodies and headers are never logged.

Defaults allow provider operations and read-only PyPI/npm downloads. Additional
HTTPS access requires exact host/path/method rules in the policy. Interpreter
downloads from GitHub need explicit rules for the release and asset hosts.
Private registries and secret-bearing MCP servers are not supported.

Runtime tuning (all optional):

- `TTH_RUNTIME_IDLE_REAP_SECONDS` — how long an idle conversation keeps its
  harness process before the proxy closes it (default 300). History and the
  native session are kept; the next turn resumes. Lower it when many
  short-lived conversations share one sandbox.
- `TTH_RUNTIME_MAX_RUNTIMES` — live harness processes per proxy worker
  (default 20). Beyond it new turns fail with `conversation_busy`
  ("runtime capacity reached") until a runtime is closed or reaped. Clients
  can release one early with `POST /conversations/{id}/runtime/close`. The
  close is refused with `409 conversation_busy` while a turn, background
  activity or harness switch is in flight. Runtimes are per worker and are
  not handed between workers, so with several proxy workers behind one
  address the close is also refused (same code, `reason:
  runtime_owned_by_other_worker`) when it lands on a worker that does not
  hold the conversation; retry, or let the idle reap release it.
  `?release_sandbox=true` also stops the conversation's sandbox scope: its
  containers and network go unless another runtime in this process uses
  them. This works even after the idle reap closed the runtime. The volumes
  stay, so the conversation still resumes; the next session recreates the
  containers. A stop cannot see another proxy process using the same state
  root, so with several processes it removes that process's containers too.
  The Python client exposes it as `close_runtime(..., release_sandbox=True)`.

The host control token is stored in the proxy database and differs from the
split token inside the scope. Gateway control authenticates the host token and
forwards only to that scope's split. Agents cannot use the host control route.

Containers drop all capabilities, disable privilege escalation, and run with
resource limits. The internal network has no host bridge address; direct
external traffic is blocked. Image/config drift recreates containers on next
use; schedule upgrades while conversations are idle.

Every mount set gets its own scope, so each linked worktree (for example one
per Agentbahn workflow run) adds a scope. The proxy reclaims them in two tiers:

- Containers and the internal network are disposable: they are removed once
  the scope has been unused for `TTH_SANDBOX_CONTAINER_IDLE_SECONDS` (default
  86400), or at the next pass after they stop running, e.g. after a Docker
  Desktop restart left them unstartable. The next session in that scope
  recreates them.
- The `-home`/`-data` volumes, the private state directory and the sandbox row
  keep harness sessions and caches, so old conversations still resume
  natively. They are purged when a host path the scope mounts no longer exists
  (its worktree was deleted), or after `TTH_SANDBOX_PURGE_IDLE_SECONDS`
  (default 7776000, 90 days; `0` keeps them). A missing path under a
  `TTH_SANDBOX_MOUNT_ROOTS` entry that is itself missing or empty does not
  count: that root is not mounted (a proxy container started without it, a
  detached drive), so the pass logs a warning and keeps the scope.

Each scope needs its own Docker network, and Docker's default address pools
allow only about 30 bridge networks. Keep the container idle period short, or
close finished runs with `release_sandbox`, when many worktrees get a scope;
otherwise preparation fails with `sandbox_unavailable` (reason
`network_pool_exhausted`).
A longer-term fix is a wider `default-address-pools` in the Docker daemon
settings, for example `{"base": "10.200.0.0/16", "size": 24}`.

Scopes with a live harness runtime in this process are never reclaimed. The
reaper passes every `TTH_SANDBOX_REAP_INTERVAL_SECONDS` (default 600, and
shorter than the container idle period), first 30 seconds after startup.
`TTH_SANDBOX_REAPER=0` stops it reclaiming; passes still mark the scopes this
process uses. It only considers scopes whose state directory is under this
proxy's `TTH_SANDBOX_STATE_DIR`, so legacy `tth-<kind>` containers and scopes
prepared under another state root (a second proxy, or a live test's temporary
one) are never touched. With several proxy processes sharing a state root, a
scope used only by another process is judged by its `last-used` state file.
Processes touch it when a runtime binds to or leaves the scope, and on every
pass while it is in use. Per-scope lock files live in the state root's
`.locks` directory and are kept after a scope is purged.

After reclaiming, each pass removes images nothing needs any more (see
[Custom sandbox images](#custom-sandbox-images)): derived images this state
directory built that no container of any state uses and that no scope under
it wants on its current harness image, and untagged images labelled
`tth.image=base` or `tth.image=gateway`, the leftovers of rebuilding the
harness and gateway images, that no container uses. Derived images of other
state directories on the same daemon are left alone. Images inherit labels, so
an untagged image of your own built `FROM` a harness image counts as a
leftover too. A pass never forces a removal, skips an image a preparation is
using, deletes the lock files of derived images that are gone, and skips image
cleanup when Docker is unreachable. Images rebuilt before the `tth.image`
label existed are not recognized; remove those once with `docker image prune`.
BuildKit's build cache is not touched; reclaim it with `docker builder prune`.

## Running the proxy in a container

`deploy/proxy.Dockerfile` packages the proxy, for `deploy/run-proxy.sh` on one
machine and for single-host bundles such as a Docker Compose file that runs
Agentbahn beside it. Build it from the repo root with `TAG=<tag> docker buildx
bake proxy` (image `tth-proxy:<tag>`). The
image holds the package, the Django host and the build contexts (`tth-*/`,
`deploy/`, `docker-bake.hcl`), so it can build missing split and gateway
images, plus the docker CLI with buildx and git. Docs, the wiki and tests are
left out, so editing them never changes the image. The proxy
still drives the host's Docker daemon through its socket: sandboxes, gateways
and images are created next to the proxy container, not inside it.

Mounts:

| Mount | Why |
|---|---|
| `/var/run/docker.sock` | the daemon the proxy drives; mount the socket `DOCKER_HOST` or the Docker context names there (rootless Docker's is under `/run/user/<uid>/`) |
| every project root at its host path, e.g. `-v "$HOME/dev:$HOME/dev"` | sandboxes mount projects at the paths clients name (harness configurations and Git worktrees embed absolute paths); list them in `TTH_SANDBOX_MOUNT_ROOTS` |
| each provider login directory at its host path, e.g. `-v "$HOME/.claude:$HOME/.claude"` | the gateway reads the host login and rotates it in place; mount the directory, not the file, and name the file with `TTH_SANDBOX_<KIND>_AUTH_FILE` (the container's `$HOME` is not yours) |
| a host directory at `/var/lib/tth`, e.g. `-v "$HOME/.local/state/tth:/var/lib/tth"` | database, scope state, log and generated keys; a **host directory**, not a named volume (see below) |

Environment:

- `HOST_UID`, `HOST_GID` (default 1000): `id -u` and `id -g` of the host user
  who owns the projects and logins. The entrypoint starts as root, reuses or
  creates that group and user (a GID such as macOS's 20 that the image
  already has is reused), adds the Docker socket's group, gives the user a
  writable `TTH_HOME` (default `/home/tth`), hands it the data directories,
  and drops privileges with `setpriv`. Images the proxy builds embed the same
  ids, so files agents write in a project stay the host user's. `HOST_UID=0`
  is refused, and so is a socket the user still cannot use.
- `TTH_SANDBOX_MOUNT_ROOTS` (required): colon-separated project roots, each
  mounted at the same path. `serve` refuses to start while one does not exist
  in the container.
- `TTH_SANDBOX_<KIND>_AUTH_FILE`: the mounted login file per kind, e.g.
  `TTH_SANDBOX_CLAUDE_AUTH_FILE=$HOME/.claude/.credentials.json`. API key
  variables (`ANTHROPIC_API_KEY` and the like) work as on the host. A key
  that is set wins over the login inside the sandbox; an empty one counts as
  unset, so a Compose file may pass optional keys as `KEY: ${KEY:-}`.
- `TTH_GATEWAY_NETWORK`: a user-defined bridge network the proxy container is
  attached to (`--network`). Without it the proxy cannot reach the gateways'
  loopback ports from inside its container.
- `TTH_HOST_PATH_MAP`: only when the daemon sees the proxy's paths elsewhere
  and automatic detection is not enough (see below).
- `TTH_ALLOWED_HOSTS`: the host names clients use, comma-separated, for
  example `tth,localhost,127.0.0.1` for a Compose service named `tth`. Keep
  `127.0.0.1`: the image's health check uses it.
- `TTH_TOKEN_OUTPUT_FILE`: when set, `serve` runs
  `talktoharnesses_issue_token --username "$TTH_TOKEN_USERNAME" --output-file
  "$TTH_TOKEN_OUTPUT_FILE"` (user `agentbahn` by default) before it starts,
  so the client finds a valid token there. The running service checks the file
  again every six hours, so a token does not expire under a service that runs
  for longer than its 30 days. The file is mode 0600 and owned by
  `HOST_UID`; a client in another container must run as that user to read it.
  When the client rotated the file's token through the API (or the admin
  issued another), the command keeps that replacement while it is valid
  instead of invalidating it: the file stays stale, a warning says so, and the
  output reports `"replaced": true`. A missing or empty file always gets a
  token, and a file token that is merely close to expiry is renewed, whatever
  `TALKTOHARNESSES_API_TOKEN` holds. `manage talktoharnesses_issue_token
  --output-file ... --force` writes a new one.
- `TTH_PROVIDER_LOGINS` (default on): the token's user also gets the
  `talktoharnesses.manage_provider_logins` permission, which the sign-in
  endpoints (`/credentials/{kind}/logins`, `DELETE /credentials/{kind}`)
  require. `0` leaves the user's permissions as they are; it does not take the
  permission away. Outside the container,
  `talktoharnesses_issue_token --allow-provider-logins` grants it, as does the
  Django admin.
- `TTH_LOGIN_DIR`: where the logins made through those endpoints are kept, one
  directory per kind holding the kind's native login file, mode 0700. Unset, it
  is `logins` beside `TTH_SANDBOX_STATE_DIR`. A kind uses its
  `TTH_SANDBOX_<KIND>_AUTH_FILE` first, then the login kept here, then the one
  under `$HOME`. A sign-in runs the kind's own CLI in a short-lived container
  of its `tth-<kind>` image, which reaches the provider directly and has no
  project mounted; images built before 2026-12-09 have no sign-in command and
  must be rebuilt.
- `TTH_SECRET_KEY` / `TTH_SECRET_KEY_FILE`, `TALKTOHARNESSES_JWT_SIGNING_KEY` /
  `TALKTOHARNESSES_JWT_SIGNING_KEY_FILE`: when none is set (blank counts as
  unset), `serve` and `manage` write random keys to `$TTH_SECRETS_DIR` once, and
  the settings read them from there, so tokens survive restarts and
  `docker exec` sessions use the same keys. A container started as another
  user (`--user`, Compose `user:`) skips the root setup and generates them as
  that user, which then needs write access to the directory, or fails saying
  so. With `TTH_DEBUG=0` (the image's default) the settings refuse to fall back
  to the fixed local development keys.
- `TALKTOHARNESSES_TOKEN_TTL_DAYS` (default 30), `TTH_SANDBOX_IMAGE_TAG`,
  `TTH_PORT` (default 8010) and the other variables of this document.
- Image defaults: `TTH_DEBUG=0`, `TTH_LOG_LEVEL=INFO`,
  `TTH_DB_PATH=/var/lib/tth/db/db.sqlite3`, a blank `TTH_DATABASE_URL` (the
  image has no PostgreSQL driver, so a `TTH_DATABASE_URL` in a mounted env
  file, such as Agentbahn's, does not take it off its SQLite file),
  `TTH_SANDBOX_STATE_DIR=/var/lib/tth/sandboxes`,
  `TTH_LOG_FILE=/var/lib/tth/log/backend.log`,
  `TTH_SECRETS_DIR=/var/lib/tth/secrets`,
  `TTH_LOGIN_DIR=/var/lib/tth/logins`, and
  `OTEL_EXPORTER_OTLP_ENDPOINT=false` (the OpenTelemetry SDK is a dev
  dependency and not installed). Each data path moves on its own, so mount a
  host directory wherever you point it; the entrypoint treats a blank one as
  its default. Each data directory (and that of `TTH_TOKEN_OUTPUT_FILE`) must
  be the proxy's own: the entrypoint hands it to `HOST_UID` recursively, so it
  refuses `/`, system directories such as `/var/log`, and any directory that
  holds a project root. One it cannot hand over (a read-only mount) is left
  as it is, with a warning.

Subcommands (the container's command; the entrypoint runs each as `HOST_UID`
from `/app`):

- `serve` (default): check the mount roots, `migrate`, write the token when
  `TTH_TOKEN_OUTPUT_FILE` is set, then serve `host.asgi:application` on
  `0.0.0.0:$TTH_PORT`. Extra arguments go to Uvicorn.
- `images [KIND ...]`: `deploy/build-splits.sh` with `TTH_SANDBOX_IMAGE_TAG`
  (default `latest`): the kinds' images (all by default) and the gateway.
  Needs only the socket and `HOST_UID`/`HOST_GID`.
- `manage ARGS...`: `python host/manage.py ARGS`. Use it for one-off commands
  in a running container, `docker exec <container> /app/deploy/proxy-entrypoint.sh
  manage talktoharnesses_issue_token`, so they run as `HOST_UID` rather than
  root. A plain `docker exec` runs as root, and the settings refuse root while
  the database or log directory belongs to another user (a log or SQLite
  journal root created there would lock the server out); `docker exec -u
  "$HOST_UID"` works too.

```sh
docker network create tth
docker run -d --name tth --network tth --restart unless-stopped \
  -p 127.0.0.1:8010:8010 \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v "$HOME/dev:$HOME/dev" \
  -v "$HOME/.claude:$HOME/.claude" \
  -v "$HOME/.local/state/tth:/var/lib/tth" \
  -e HOST_UID="$(id -u)" -e HOST_GID="$(id -g)" \
  -e TTH_SANDBOX_MOUNT_ROOTS="$HOME/dev" \
  -e TTH_SANDBOX_CLAUDE_AUTH_FILE="$HOME/.claude/.credentials.json" \
  -e TTH_GATEWAY_NETWORK=tth \
  -e TTH_ALLOWED_HOSTS=tth,localhost,127.0.0.1 \
  -e TTH_TOKEN_OUTPUT_FILE=/var/lib/tth/token/agentbahn \
  tth-proxy:<tag>
```

**Bind sources.** The daemon resolves every bind source on the host, while
the proxy knows its own paths. Unless `TTH_HOST_PATH_MAP` is set, a proxy in a
container (it has `/.dockerenv`) inspects its own container through the API
(found by the full id in `/proc/self/mountinfo` or the cgroup path, else by a
hostname that is a prefix of its id) and translates each path by the bind
mount it lies under, from destination to the `Source` that `docker inspect`
reports. On native Linux a same-path mount reports its own path. On Docker
Desktop for WSL2 a distro path reports
`/run/desktop/mnt/host/wsl/docker-desktop-bind-mounts/<distro>/<hash>`, which
the daemon binds as is. On Docker Desktop for macOS a path reports
`/host_mnt/<host path>`, and the proxy binds the host path, as the docker CLI
would; that case is not yet verified on a Mac. When the translation is wrong
for your daemon, set `TTH_HOST_PATH_MAP`.

A path the proxy cannot hand to the daemon fails preparation with
`sandbox_unavailable` before an image build or container: on a **named
volume** of the proxy container, reason `path_on_volume`, because the volume's
`/var/lib/docker/volumes/<name>/_data` is no host path on Docker Desktop,
which would instead create an empty directory of that name on the host (or in
the WSL distro); under **no bind mount** at all, in the container's own file
system or a tmpfs, reason `path_not_bind_mounted`. Mount a host directory at
`/var/lib/tth` (or at least at `TTH_SANDBOX_STATE_DIR`) and the login
directories. When the daemon cannot be reached to inspect the container,
preparation fails with reason `docker_unavailable` and the next one retries;
it never falls back to untranslated paths.

**Restarts.** SQLite admits one supervisor at a time through a worker lease
(30 seconds) held under the container's hostname. After a
`docker kill` or a crash, a *new* container (for example `docker rm -f` and
`run`, or a Compose recreate) fails startup with `worker lease unavailable`
until the old lease expires, about 30 seconds; `--restart unless-stopped`
retries until then. Stop the container gracefully (`docker stop`) so shutdown
releases the lease. Either way the turns in flight keep running in their
sandboxes, and the proxy that starts next reattaches to them if it is back
within `TTH_SPLIT_DETACH_GRACE_SECONDS` (120 seconds) of the old one's stop.
A sandbox whose image, configuration or gateway a restart outdated is
replaced only once its split holds no session; until then new sessions in
it wait (`sandbox_preparing`).

## Running without sandboxes

`TTH_SANDBOX_BACKEND=none` runs every harness as an ordinary process of the
proxy's user: no Docker, on Linux, macOS and native Windows
([ADR 0011](../docs/adr/0011-hosts-without-sandboxes.md)). **Agents can then read
and change everything that user can.** Nothing in this document about policies,
gateways, images, mounts or limits applies, and a harness that names a sandbox
policy is refused.

It needs a checkout of this repository, [uv](https://docs.astral.sh/uv/), Git
(on Windows, Git for Windows, whose bash runs `.tth/setup.sh`) and a login of
each harness you use, made with its own CLI. From the checkout:

```sh
uv sync --extra host
uv run host/manage.py migrate
uv run uvicorn host.asgi:application --host 127.0.0.1 --port 8010
```

with `TTH_SANDBOX_BACKEND=none` and the host settings (`TTH_DB_PATH`, keys) in
the environment or the env file. Claude Code and Codex come with their split;
the other kinds need their CLI on `PATH` or in
`TALKTOHARNESSES_<KIND>_EXECUTABLE`. On Windows, only Claude Code, Codex,
OpenCode and `tth-harness` are supported so far.

- The first use of a kind installs its split, which can take a minute; a
  request meanwhile may answer `sandbox_preparing`. State lives in
  `TTH_LOCAL_STATE_DIR` (default `~/.local/state/talktoharnesses/local`, on
  Windows `%LOCALAPPDATA%\talktoharnesses\local`), each split's log in its
  `logs/<kind>.log`.
- `TTH_LOCAL_SPLITS_DIR` names the checkout when the package does not run from it.
- `TTH_LOCAL_ENV` lists further variables (comma-separated) harnesses inherit.
  Without it they get the usual session variables and their own kind's API
  keys, none of the proxy's.
- `TTH_LOCAL_BASH` names the bash for `.tth/setup.sh` and for the commands of
  `tth-harness`; on Windows it is by default Git's, which also comes first on
  every harness's `PATH`. The script sees the user's session variables; one
  successful run serves every kind.
- Splits end with the proxy, so a restart ends the turns in flight. Such a turn
  can show as running for up to 30 seconds after the restart, until the old
  process's lease on its conversation expires; it then ends as
  `outcome_unknown`. After a forced stop the next start waits up to 35 seconds
  for the old worker lease.
- Sign-in through the API is not available. `tth-harness` providers are saved
  through it as with Docker.

## Toolchains and caches

Agents (and workspace setup scripts, below) work in bind-mounted projects with
plain `uv`, `node`, `npm`, `pnpm` and `yarn`. Other tools a project needs in
its image, such as system packages or compilers, come from its sandbox
policy's image instructions (see [Custom sandbox images](#custom-sandbox-images)),
not from workspace setup. The proxy injects these variables
into every sandbox container so interpreter downloads and package caches land
on the persistent scope-specific `tth-scope-<id>-data` volume instead of the container's
writable layer or the project tree:

| Variable | Value |
|---|---|
| `UV_CACHE_DIR` | `/data/uv/cache` |
| `UV_PYTHON_INSTALL_DIR` | `/data/uv/python` (uv downloads the Python a project pins here) |
| `UV_LINK_MODE` | `copy` (projects and the cache sit on different filesystems) |
| `npm_config_cache` | `/data/npm/cache` |
| `npm_config_update_notifier` | `false` |
| `COREPACK_HOME` | `/data/corepack` |
| `COREPACK_ENABLE_DOWNLOAD_PROMPT` | `0` |
| `npm_config_store_dir` | `/data/pnpm/store` |
| `YARN_CACHE_FOLDER` | `/data/yarn/cache` |

They are managed like the split token: `TTH_SANDBOX_ENV_<KIND>` cannot override
them, and a container whose environment lacks them is recreated. Inspect what a
scope has cached with `docker exec tth-scope-<id> ls /data/uv/python /data/npm/cache`;
remove its data volume to start over.

The harness process itself never sees the split's own configuration: the split
moves `TTH_SPLIT_TOKEN` and `DJANGO_SETTINGS_MODULE` out of its environment once
Django is configured, so a Django project's `manage.py` inside the sandbox
resolves its own settings.

## Workspace setup

A repository declares how its environment is prepared in
**`.tth/setup.sh`** at the working directory's root. Nothing is detected or
inferred, and nothing about it crosses the API: TTH runs the file when it is
there and does nothing when it is not. It is for workspace dependencies only
(installing into the mounted project); it runs as the unprivileged service
user and cannot add system packages, which belong in the policy's image
instructions. A Python backend with a Node frontend
typically ships:

```sh
uv sync --frozen
(cd frontend && npm ci)
```

Contract:

- TTH runs `/bin/bash -e .tth/setup.sh` (no execute bit needed) with the
  working directory as cwd, as the service user, inside the kind's running
  container, before every session start or resume in that directory. The
  script sees the same mounts, resource limits and network as the harness.
- A harness's workspace roots (such as a companion repository's worktree the
  harness also writes to) are set up the same way, each from its own root's
  `.tth/setup.sh`, after the working directory and in the configured order.
  Each has its own stamp and events, and the first failure fails the session
  without setting up the roots after it. A root the policy binds read-only (a
  read-only dependency) is skipped, and so is one that does not exist or has
  no `.tth/setup.sh`, without entering the sandbox. Each directory is resolved first, so a
  symbolic link or trailing slash shares its target's stamp and lock. The
  script runs in the sandbox of the harness's policy, so the egress and image
  it needs (an interpreter download, say) come from that policy, not from a
  policy the root's own repository may have.
- Environment: `PATH`, `HOME`, `LANG=C.UTF-8`, `TERM=dumb`, `USER=agent`,
  `TTH_WORKSPACE_SETUP=1`, `TTH_HARNESS_KIND=<kind>` and the toolchain
  variables above plus the gateway proxy and public CA settings. Provider credentials, the split token and the split's
  Django settings are never passed. stdin is closed; stdout and stderr are
  merged.
- It must be idempotent. TTH stamps a successful run (a digest of the script,
  the container image and the dependency manifests and lockfiles found in the
  working directory and one level down: `pyproject.toml`, `uv.lock`,
  `requirements.txt`, `package.json`, `package-lock.json`, `pnpm-lock.yaml`,
  `yarn.lock`, `.python-version`, `.nvmrc`, `Cargo.lock`, `go.sum`,
  `Gemfile.lock` and the like) under `/data/tth/workspaces/<key>/` and skips
  the script while the stamp matches. Editing any of those, rebuilding the
  image or a failed run makes the next session run it again.
- While `.tth/setup.sh` or one of those manifests holds merge conflict
  markers (a line starting with `<<<<<<< ` or `>>>>>>> `), TTH does not run
  the script and starts the session anyway, so a harness can be the one to
  resolve the conflict. The proxy logs a warning naming the files. The stamp is
  left as it was, so the next session after the resolution runs the script,
  unless the files are back to their stamped content (after
  `git merge --abort`, say). A conflict in any other file, such as a manifest
  more than one level down, does not hold the script back.
- Each kind stamps a directory separately, so every kind that opens a session
  there runs the script once. The runner also takes a `flock` on the
  directory itself, which all kinds' sandboxes share through the bind mount,
  so two kinds never run setup in one directory at the same time; the second
  waits (within the setup timeout) and then finds the dependencies installed.
  A filesystem that cannot lock a directory runs setup without that lock;
  the runner reports `directory_lock: false` on its `start`, `skip` or
  `conflicted` phase.
  The proxy logs a warning, `workspace setup in <container> for <directory>
  could not take the shared directory lock`, naming the container and directory.
  The normal locked path omits the field. Other lock errors, including EINVAL,
  fail setup rather than silently disabling the lock.
- Exit status 0 is success. Anything else fails the session: the turn ends
  with `turn_failed` / `session_failed` carrying `workspace_setup_failed` and
  a reason (`exit_status`, `timeout`, `lock_timeout`, `runner_error`); the
  turn is not retried. The redacted last 4 KiB of output travel in the
  `workspace_setup_completed` event; the full output is in the proxy log and
  in `/data/tth/workspaces/<key>/setup.log` (capped at 4 MiB).
- `workspace_setup_started` and `workspace_setup_completed` events bracket a
  run so clients can show "preparing workspace"; a missing script, a
  matching stamp or a script held back by conflict markers emits nothing.
- Concurrent sessions in the same directory and kind wait for each other
  (`asyncio` lock in the proxy, `flock` on the data volume). Different kinds
  do not serialize; keep the script safe to run twice.

Tuning:

- `TTH_WORKSPACE_SETUP=0` disables workspace setup entirely (operator kill
  switch; scripts are ignored).
- `TTH_WORKSPACE_SETUP_TIMEOUT` — seconds a run may take before its process
  group is killed (default 900).

## Custom sandbox images

A project's sandbox policy may carry image instructions: Dockerfile text
without `FROM` (field `image_dockerfile`, at most 16,384 characters). They are
the only way to customize a sandbox image. TTH applies them to the harness
image of every kind the policy's sandboxes run, for example:

```dockerfile
USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends g++ rustc cargo \
    && rm -rf /var/lib/apt/lists/*
```

Contract:

- Allowed instructions: `RUN`, `ENV`, `ARG`, `USER`, `WORKDIR`, `COPY`, `ADD`
  and `LABEL`. Saving a policy rejects `FROM`, every other instruction
  (`CMD`, `ENTRYPOINT`, `HEALTHCHECK`, `VOLUME`, `EXPOSE`, `SHELL`, ...), any
  option on `RUN` (`--mount`, `--network`, `--security`, `--device`, ...) or
  on `ENV`, `ARG`, `USER`, `WORKDIR` and `LABEL`, and `COPY` and `ADD` options
  other than `COPY --from`, `--chown`, `--chmod`, `--link`, `--parents`,
  `--exclude` and `ADD --chown`, `--chmod`, `--link`, `--checksum`,
  `--keep-git-dir`, `--exclude`, `--unpack`, written as plain `--name=value`.
  It also rejects control characters and text ending inside a line
  continuation or an open heredoc. Comments, line continuations (blank and
  comment lines inside one are skipped, and the pieces are joined without a
  space) and heredocs follow Docker's rules. Line endings are normalized and
  blank text means no instructions.
- TTH never builds the text as written. It builds a Dockerfile it writes from
  what it parsed: every instruction on one line, `RUN` as a JSON exec form in
  the harness image's shell (`RUN ["/bin/sh", "-c", "<command>"]`) with `<`
  escaped and its heredoc bodies folded into the command, and `COPY` and `ADD`
  without heredocs as JSON arrays. BuildKit therefore finds no option,
  instruction or heredoc the check did not. A `COPY` or `ADD` heredoc is kept
  as a heredoc, so that instruction takes only plain paths and options,
  without quotes, backslashes or `$` variables, and names its heredocs
  `<<NAME`, `<<'NAME'` or `<<"NAME"`.
- The harness and gateway images mount no BuildKit cache, so nothing a policy
  build leaves in one can reach them. Harness images built before that change
  read a `/root/.cache/uv` cache mount; after rebuilding them, drop it with
  `docker builder prune --filter type=exec.cachemount`.
- The build has no context: `COPY` and `ADD` work only with `--from=<image>`,
  heredocs or URLs, never host files. It runs as root with the host's normal
  network access, not the policy's egress rules, on the Docker daemon's own
  builder (named after the current Docker context) whichever buildx builder
  is selected, so `FROM` finds the local harness image.
- After the text TTH appends a trailer, read from the harness image, that
  restores its `WORKDIR`, `HOME`, `DJANGO_SETTINGS_MODULE` and `USER`, so start
  with `USER root` to install packages; the split still runs as `agent`. A
  harness image that leaves `USER` or `WORKDIR` empty gets Docker's defaults,
  `root` and `/`.
- Install to system paths such as `/usr`, `/usr/local` or `/opt`. `/home/agent`
  and `/data` are named volumes, and image content there reaches only a new,
  empty volume.
- The image is tagged `tth-<kind>-custom:<hash>`, where the hash covers the
  state directory, the harness image id and the text, and carries the
  `tth.image=derived`, `tth.derived`, `tth.state`, `tth.kind`, `tth.base-id`,
  `tth.dockerfile-sha256` and `tth.contract` labels. List them with
  `docker images --filter label=tth.derived=1`. Proxies with different state
  directories on one daemon build and remove separate images.
- It is built lazily, when a sandbox of that policy is prepared, after the
  harness image is ensured and before the scope's lock is taken, so reaping or
  closing that scope never waits for a build. The first session after the
  instructions change or the harness image is rebuilt waits for the build;
  requests meanwhile get the retryable `sandbox_preparing` error, up to the
  build timeout. A rebuilt harness image changes the tag, so an image built on
  the old one is never used; its container is recreated on the new image at
  the next preparation. A harness image rebuilt during a build is built on
  once more, then preparation fails with `custom_image_build_failed`.
- Each build is checked against the harness image: user, working directory,
  entrypoint, command, health check, ports, volumes, stop signal and shell must
  be unchanged; `HOME`, `VIRTUAL_ENV` and every variable starting with `UV_`,
  `PYTHON`, `DJANGO_`, `TALKTOHARNESSES_` or `TTH_` must keep the harness
  image's value, or stay unset; `PATH` must keep the harness image's
  directories in order (adding to it is fine); and the harness image's layers
  must come first. A failed build or check removes the image and fails
  preparation with `sandbox_unavailable`, reason `custom_image_build_failed`;
  the build output is only in the proxy log. There is no fallback to the
  harness image.
- The gateway never receives the instructions, and a policy without them is
  stored and served without the `image_dockerfile` field, so clients built
  before it existed still read it. Old images are removed by the scope reaper
  (see above).

Project dependencies still belong in `.tth/setup.sh`.

## RTK command rewriting

[RTK](https://github.com/rtk-ai/rtk) rewrites shell commands to `rtk <cmd>`
so the harness reads a token-trimmed version of the output. The pinned
release binary (`RTK_VERSION` build arg) is installed in the claude, codex,
cursor, opencode, grok, muse, and antigravity images. prime_agent runs shell commands
inside its one tool, a Python REPL, so no RTK hook sees them; that image is
untouched. Integration
differs per kind:

| Kind | Mechanism | Where it lives |
|------|-----------|----------------|
| claude | in-process SDK `PreToolUse` hook calling `rtk hook claude` | `tth_claude.harness.rtk_hook` (the split runs with `setting_sources=[]`, so no settings.json) |
| cursor | `preToolUse` hook (`rtk hook cursor`) | `/home/agent/.cursor/hooks.json`, seeded |
| opencode | plugin calling `rtk rewrite` | `/home/agent/.config/opencode/plugins/rtk.ts`, seeded |
| codex, muse | RTK's Codex rules file (prompt-level; the model follows it) | `/home/agent/.codex/AGENTS.md`, seeded with the `RTK.md` rules inlined (Codex does not expand the `@file` reference `rtk init` writes; Muse loads the file as compatible personal rules) |
| grok | the same rules file, in Grok's global rules location | `/home/agent/.grok/AGENTS.md`, seeded with the same inlined rules |
| antigravity | the same rules file, in agy's global rules location | `/home/agent/.gemini/GEMINI.md`, seeded with the same inlined rules |

RTK has no hook for Codex, Grok, Muse, or Antigravity, so those kinds get RTK's own Codex
rules text in a file their system prompt already includes; the split adapters
and the canonical TTH prompt are untouched. Muse reads `~/.codex/AGENTS.md`
unless its `context.foreign_personal_rules` setting is off.

"Seeded" files are written by `rtk init --global …` in a one-shot container
against the kind's home volume (no network, all capabilities dropped) every
time the sandbox is prepared, right after credential seeding; seeding is
idempotent and this also upgrades existing homes after an image bump. Seeding
fails open when `rtk` is missing or errors. Claude's separate command guard
checks the final rewritten Bash command through the gateway and fails closed,
even with yolo enabled. Other providers are checked only when they emit command
approval requests. The UI reports this coverage: the blocklist cannot prevent
execution through unobserved tools or arbitrary scripts.

Confirm inside a prepared sandbox:

```sh
docker exec <codex-scope-container> rtk --version
docker exec <codex-scope-container> cat /home/agent/.codex/AGENTS.md
docker exec <grok-scope-container> cat /home/agent/.grok/AGENTS.md
docker exec <cursor-scope-container> cat /home/agent/.cursor/hooks.json
docker exec <claude-scope-container> rtk gain --history   # rewrites recorded so far
```

## OpenTelemetry

The proxy retains its existing OTLP configuration. Managed agent containers
set `OTEL_SDK_DISABLED=true`; host collector endpoints and secret headers are
not forwarded into the sandbox. The shared split telemetry implementation honors
this flag. Directly deployed splits retain their existing telemetry configuration.

## Live gates

The docker sandbox path has an opt-in gate: `TALKTOHARNESSES_SANDBOX_DOCKER=1`
runs `tests/live/test_sandbox_docker.py` and
`tests/live/test_custom_sandbox_image_live.py`. The latter builds small images
on the local `tth-codex` image from instructions with a `COPY` heredoc, a
`RUN` heredoc script and `<<` in a command, checks that the derived image runs
as `agent` with their results, gets a new tag after its base is rebuilt, and
that image cleanup removes the superseded one. It removes everything it
created, and its cleanup runs under a temporary state directory, so it never
removes another proxy's images.

Workspace setup has its own credential-free gate:
`TALKTOHARNESSES_SANDBOX_WORKSPACE=1` runs
`tests/live/test_sandbox_workspace_live.py`, which boots a throwaway container
(kind `claude` by default, `TALKTOHARNESSES_SANDBOX_WORKSPACE_KIND` to change
it; the image must be built), provisions a repository that pins Python 3.13 and
carries a `frontend/package.json` through `.tth/setup.sh`, and checks the
stamp, skip, failure, cache and hygiene contracts (`/opt/tth/venv` stays
read-only and `/v1/health` stays 200). It downloads a Python and an npm
package, so it needs network access.

Every kind has a sandbox live gate: `tests/live/test_<kind>_sandbox_live.py`,
enabled with `TALKTOHARNESSES_LIVE_<KIND>_SANDBOX=1`. The fixture selects the
sandbox policy/provider, assigns an isolated scope, and cleans them up
afterward. The full create/resume journey uses the official TTH HTTP client
while TTH handles workspace mounting, gateway control, managed container startup, and
credential proxying:

```sh
TALKTOHARNESSES_LIVE_GROK_SANDBOX=1 \
  uv run pytest tests/live/test_grok_sandbox_live.py -q -s --tb=short
```

Each sandbox gate specifically requires the kind's host credential file (see
the auth-file table above) and removes the kind's API-key env var, proving
that seeded host-file authentication works on its own. A missing
`tth-<kind>:latest` image is built on demand; pre-build it to keep the gate
fast. OpenCode's
host file is created by `opencode auth login`. Native host logins are virtualized
on every scope preparation, and the gateway reloads credentials for requests.

A focused login compatibility gate creates and resumes a conversation for each
provider without requiring unrelated tool features:

```sh
TTH_SANDBOX_IMAGE_TAG=latest TALKTOHARNESSES_POLICY_PROVIDERS=1 \
  uv run --extra host pytest \
  tests/live/test_policy_provider_sessions.py -q
```
