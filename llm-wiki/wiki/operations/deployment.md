---
type: operation
title: Deployment
status: maintained
audiences:
  - developer
tags:
  - type/operation
  - audience/developer
last_verified: 2026-12-28
verified_against_commit: 14f9a65bc8e5c6f76ce5268181d98bdae7cd2834
---

# Deployment

The proxy always runs in a container: the `tth-proxy` image
(`deploy/proxy.Dockerfile`), which serves the repository's `host/` Django
project. On one machine `deploy/run-proxy.sh` (`make backend`) builds and starts
it; Compose bundles such as Agentbahn's run the same image (see
[Proxy container](#proxy-container)). Before 2026-10-17 `make backend` served
`host/` with Uvicorn on the host. The Django app hosted there requires
auth/contenttypes, `TALKTOHARNESSES_JWT_SIGNING_KEY` of at least 32 bytes not
equal to `SECRET_KEY`, and SQLite FTS5 or PostgreSQL.

Wrap ASGI with `talktoharnesses_lifespan`. The image's `serve` runs the
migrations once before it serves; the package itself never auto-migrates. The repository provides a split Dockerfile per harness kind (`tth-*/Dockerfile`, rendered by `scripts/render_dockerfiles.py`) and a build script, but no systemd units, Helm charts, or reverse-proxy templates.

Initial client tokens are issued inside the trusted host. A host using the
standard Django admin can enable `/admin/` and generate a token for an active
Django user from the TTH API tokens admin. The raw value must be copied from the
immediate result page into the client's secret configuration. Deployment
scripts run `manage.py talktoharnesses_issue_token` instead, which is
idempotent: it creates the service user and keeps a current token that still
stays valid long enough (see
[Authenticate with JWT](../requirements/authenticate-with-jwt.md)).

The repository's own host (`host/settings.py`) reads `TTH_SECRET_KEY` and
`TALKTOHARNESSES_JWT_SIGNING_KEY` from a `*_FILE` variable first (the file's
stripped content), then the plain variable, then a generated file in
`TTH_SECRETS_DIR`, and only then falls back to fixed local-development keys,
which it refuses when `TTH_DEBUG` is off. A blank variable counts as unset.
It serves the admin's static files itself, also with `TTH_DEBUG` off
(`host/asgi.py`, `tests/unit/test_host_asgi.py`).
`TALKTOHARNESSES_TOKEN_TTL_DAYS` (default 30, a positive whole number) sets
the token lifetime.

SQLite is single-supervisor. PostgreSQL is the multi-worker profile. The repository's host (`host/settings.py`) uses PostgreSQL when `TTH_DATABASE_URL` (`postgres://` or `postgresql://`, libpq parameters such as `sslmode` or `connect_timeout` in its query, passed as `OPTIONS` to Django's connections and the LISTEN connection) is set, and otherwise SQLite at `TTH_DB_PATH`; any other scheme fails at startup without echoing the URL. The `host` extra includes the `postgres` extra (Psycopg 3); the `tth-proxy` image installs neither and sets `TTH_DATABASE_URL` blank, so a URL in the env file `deploy/run-proxy.sh` mounts (Agentbahn's) leaves it on its own SQLite file. `manage.py talktoharnesses_copy_database --source <sqlite path>` moves a SQLite database into a migrated, empty PostgreSQL one: it checks that the applied migrations match, that the target's model tables are empty apart from what `migrate` creates, the source's `PRAGMA integrity_check`, and that the source holds no value PostgreSQL refuses (text over a `CharField`'s `max_length`, a NUL in text or JSON), naming each column before writing anything, except that tool names from before `limit_tool_name` are shortened to 255 characters the way new writes are; copies every model's rows with their primary keys and timestamps in one transaction (about ten tables keep `owner_id = str(user.pk)` without a foreign key, so renumbering copies are out), without the FTS5 tables (PostgreSQL computes `search_vector`) or the SQLite worker lease, and resets the sequences past SQLite's `AUTOINCREMENT` high-water mark, so a deleted user's key is never reissued; then compares every row field by field and every `search_vector`, exiting non-zero on a mismatch. `--verify-only` repeats the comparison. Evidence: `src/talktoharnesses/django/database_url.py`, `src/talktoharnesses/django/management/commands/talktoharnesses_copy_database.py`, `tests/unit/test_host_settings.py` and, in the PostgreSQL CI lane, `tests/test_copy_database.py`. Harness kinds need no enablement configuration: the proxy spawns each kind's Docker sandbox on demand, builds a missing image locally, records the sandbox and its split token in the database, and reattaches to running containers after a restart. A restart, graceful or not, keeps the turns in flight: shutdown detaches from them, the proxy that starts next reattaches before it prepares any sandbox, and a sandbox the restart outdated (a rebuilt harness or gateway image) is replaced only once its split holds no session, with new sessions there waiting on `sandbox_preparing` ([Split session reattach decision](../decisions/split-session-reattach.md)). CLI/SDK discovery and provider authentication belong to the split. Managed Docker splits use the proxy's documented container restrictions.

With `TTH_SANDBOX_BACKEND=none` the host needs no Docker and may be native
Windows: the proxy runs from a checkout with Uvicorn and starts each split as a
local process with the user's own logins, unsandboxed. See the
[Hosts without sandboxes decision](../decisions/hosts-without-sandboxes.md) and
the repository's `deploy/README.md` (Running without sandboxes).

Muse Code uses port 8117 and image `tth-muse`. The proxy forwards
`META_API_KEY` and seeds `~/.config/muse/auth.json` when present;
`TTH_SANDBOX_MUSE_AUTH_FILE` overrides the source. Deployment evidence:
`src/talktoharnesses/remote/sandbox.py`, `src/talktoharnesses/remote/sandbox_auth.py`, and `tth-muse/Dockerfile`.

Antigravity uses port 8118 and image `tth-antigravity`, which installs `agy`
into `/opt/harness/antigravity` from its pinned release archive
(`ANTIGRAVITY_VERSION`, checked against its SHA-512; agy's install script would
take the latest release, and the adapter validates agy's ACP messages
strictly). The proxy seeds the agy Google login
`~/.gemini/antigravity-cli/antigravity-oauth-token` when present
(`TTH_SANDBOX_ANTIGRAVITY_AUTH_FILE` overrides the source) and forwards
`GEMINI_API_KEY` as the fallback. The gateway's `google` provider admits only
agy's model, sign-in and refresh routes, listed in
[Project sandbox policies](../requirements/project-sandbox-policies.md) and
defined in `src/talktoharnesses/gateway/routes.py`; agy's telemetry stays off.
Deployment evidence: `src/talktoharnesses/gateway/routes.py`
and `tth-antigravity/Dockerfile`.

Sandboxes provision project environments themselves: a working directory's
`.tth/setup.sh` installs workspace dependencies inside the kind's container
before a session starts there, toolchain caches live on the per-kind `/data`
volume, and `TTH_WORKSPACE_SETUP=0` / `TTH_WORKSPACE_SETUP_TIMEOUT` tune it.
System packages and compilers come from a project policy's image
instructions, which the proxy builds on the harness image at first use and
rebuilds after the harness image changes; the scope reaper removes images
nothing needs any more. See
[Customize sandbox images](../requirements/customize-sandbox-images.md) and
the repository's `deploy/README.md` (Custom sandbox images). Upgrading
from images that exported `UV_PROJECT_ENVIRONMENT` recreates every kind's
container on its next request. The operator contract is in the repository's
`deploy/README.md` (Toolchains and caches, Workspace setup); see
[Provision sandbox workspaces](../requirements/provision-sandbox-workspaces.md).

## Proxy container

`deploy/proxy.Dockerfile` (bake target `proxy`, image `tth-proxy:<tag>`) is how
the proxy runs, on one machine and in single-host bundles such as a Docker
Compose file beside Agentbahn. The image holds the repository tree, the docker
CLI with buildx and git, and drives the host daemon through the mounted socket.
Its entrypoint, `deploy/proxy-entrypoint.sh`, starts as root, adopts
`HOST_UID`/`HOST_GID` (reusing a GID the image already has) plus the socket's
group, prepares the data directories (each of `TTH_DB_PATH`,
`TTH_SANDBOX_STATE_DIR`, `TTH_LOG_FILE`, `TTH_SECRETS_DIR` and, for the logins
made through the API, `TTH_LOGIN_DIR` moves on its
own, but must be the proxy's own: `/`, system directories such as `/var/log`
and directories holding a project root are refused, since they are handed
over recursively, and a read-only one is left as it is with a warning) and
drops privileges with `setpriv`. `serve` and `manage` then generate
missing keys as that user; a container started as another user skips the root
setup and generates them the same way, or fails saying it cannot. Subcommands are `serve` (refuses to start while a
`TTH_SANDBOX_MOUNT_ROOTS` entry is missing, migrates, writes the API token to
`TTH_TOKEN_OUTPUT_FILE` when set, which the service then keeps valid while it
runs, serves on port 8010), `images [KIND ...]`
and `manage ARGS...`. A token the client rotated through the API since is not
reissued on restart while it is valid, so the client keeps working; a missing
token file, or one whose token is merely close to expiry, always gets a new
token. `host/settings.py` refuses to run as root while the database or log
directory belongs to another user, so a plain `docker exec` (root) cannot
leave files the server can no longer write.

`deploy/run-proxy.sh` (`make backend`, `make backend-logs`, `make
backend-stop`) runs the image on one machine as container `tth`, with the same
host name, so a recreated container keeps its worker id, on network `tth` and
`127.0.0.1:8010`. It mounts the Docker socket, each `TTH_SANDBOX_MOUNT_ROOTS`
entry (default `$HOME/dev`) and the directory of every login the image's
credential table names that exists under `$HOME` (or at its
`TTH_SANDBOX_<KIND>_AUTH_FILE`), at their own paths, plus `TTH_DATA_DIR`
(default `$HOME/.local/state/tth`, refused inside a mount root) at
`/var/lib/tth`. The socket is the one `DOCKER_HOST` or the current Docker
context names. It reads the env file `host/settings.py` would (`TTH_ENV_FILE`,
`AGENTBAHN_ENV_FILE`, `~/.config/agentbahn/env`, `.env`) without overriding the
shell, mounts it for the proxy to load, passes on the API key variables and
key files set in either, writes user `local`'s token to
`$TTH_DATA_DIR/token/local`, and maps `host.docker.internal` to the host: the
MCP relay sends loopback servers there, since `127.0.0.1` in the container is
the container. Everything is checked before a running container is touched. A
rerun rebuilds the image and recreates the container when a fingerprint of the
image id and every run setting (label `tth.run`) changed, so a new login or
key applies on the next run; the build skips the default provenance
attestation, whose timestamps gave every build a new id, and the image copies
only what the proxy runs and builds, so docs, wiki and test edits leave it
alone. The first start with an empty `TTH_DATA_DIR` copies the database of the
proxy that `make backend` used to run on the host (`TTH_DB_PATH`, else
`host/db.sqlite3`) and removes the containers and networks of the scopes in
its state directory (volumes stay, so sessions resume); tokens signed with
that proxy's development key must be reissued. The proxy the unit and end-to-end tests start in
their own process is the only one outside a container; it alone uses the
gateway's loopback control port.

Two proxy settings make this work. `TTH_GATEWAY_NETWORK` attaches every scope
gateway to a network the proxy shares, without a host port, and the proxy
reaches it as `http://<scope>-gateway:8080/split`. Bind sources are translated
for the daemon: `TTH_HOST_PATH_MAP` (a JSON object of proxy path prefix to
daemon path) or, in a container, the container's own bind mounts read through
the Docker API. The container is found by the full id in
`/proc/self/mountinfo` or the cgroup path, or by a hostname that is a prefix
of its id, never by a container name. Each bind maps to the `Source` Docker
reports, except that Docker Desktop for macOS's `/host_mnt/<host path>` maps
to the host path (not yet verified on a Mac). Paths on a named volume of the
proxy container fail with `sandbox_unavailable`, reason `path_on_volume`, and
paths under no bind mount with reason `path_not_bind_mounted`, because Docker
Desktop resolves bind sources on the host and silently creates missing ones
there. The data directory (`/var/lib/tth`) must therefore be a host directory.
An inspection that fails (Docker unreachable) fails the preparation with
`docker_unavailable` and is retried, never replaced by untranslated paths.
These path checks (the state directory, the login and every project and
read-only root), the credential check and the `TTH_GATEWAY_NETWORK` check
run before any image build or container. The sources the proxy asked for are
recorded with each sandbox container and in the gateway's configuration, so a
corrected host path map recreates both instead of reusing empty binds. A ready
record whose gateway address belongs to another `TTH_GATEWAY_NETWORK` setting
(the proxy moved into or out of a container) counts as not running, and the
next preparation moves the gateway.

`TTH_GATEWAY_LOG_DENIED_PATHS=1` makes each scope gateway also record every
denial's method and path (never the query) in `denials.jsonl` in the scope's
state directory; the log line keeps only the host. It is off by default, since
paths can carry arbitrary text and the file grows with every denial; the live
gates turn it on. It needs a gateway image labelled with the `denied-paths`
feature (preparation fails with `gateway_outdated` otherwise), and a running
gateway whose configuration disagrees with the setting is recreated. A gateway
reads its configuration strictly, so the policy fields it never reads (the
image text, `providers` and `companion_repositories`) are left out of it,
and an older gateway image keeps serving policies that list a later kind or
name companions. A sandbox of a kind added since the feature label
(Antigravity) needs the image's `kind-<kind>` feature, and its preparation
fails `gateway_outdated` otherwise (`kind_feature` in
`src/talktoharnesses/remote/isolated_sandbox.py`; `deploy/gateway.Dockerfile`
must list every such kind). A Claude Code sandbox that runs on a login file
needs the image's `claude-login-entry` feature the same way: an image built
before the vault kept the `claudeAiOauth` entry alone refuses a login file that
also holds the host's MCP server logins on every request, and the turn shows
only a provider error.

Several proxies can share one Docker daemon, each with its own database and
`TTH_SANDBOX_STATE_DIR`. A scope's name hashes its policy, kind and roots, so
two proxies working on the same project would pick the same container, network
and volume names, and each one's reaper would treat the other's scope as its
own idle one. `TTH_SCOPE_NAMESPACE`, when set, joins that hash and keeps the
names apart; unset or blank, scopes keep the names they always had. The second
proxy sets it; Agentbahn's SCBench installation, which runs its own copy of
Agentbahn's development stack, uses `scbench`.

Evidence: `deploy/proxy.Dockerfile`, `deploy/proxy-entrypoint.sh`,
`deploy/run-proxy.sh`, `Makefile`, `docker-bake.hcl`, `src/talktoharnesses/remote/host_paths.py`,
`src/talktoharnesses/remote/isolated_sandbox.py`,
`src/talktoharnesses/remote/sandbox.py`, `host/settings.py`,
`src/talktoharnesses/django/management/commands/talktoharnesses_issue_token.py`,
and the operator
contract in the repository's `deploy/README.md` (Running the proxy in a
container). Tests: `tests/unit/remote/test_host_paths.py`,
`tests/unit/remote/test_isolated_sandbox.py`, `tests/unit/test_host_settings.py`
`tests/unit/django/test_issue_token_command.py`,
`tests/unit/remote/test_scoped_sandboxes.py` (the scope namespace) and
`tests/test_render_dockerfiles.py`. On 2026-10-09 a spike on WSL2 with
Docker Desktop (daemon 29.8.2) ran the container on a user-defined network
with the socket, a scratch Git project and `~/.claude` mounted at their host
paths, issued the token through `serve`, and completed one Claude turn through
the official client, then another after recreating the container on the same
data directory. A named volume at `/var/lib/tth` failed as described above.
After a hard kill, a new container cannot start until the SQLite worker lease
(30 seconds) expires.

The split and gateway images reuse a host GID that the Debian base image
already has (macOS's GID 20 is `dialout`) and share an existing UID, instead of
failing the build. UID or GID 0 fails the build, so the agent and gateway
users never alias root.

## Related

- [Engineering deployment source](../../raw/engineering/deployment.md)
- [Deployment: the proxy always runs in its container](../../raw/engineering/deployment-proxy-container.md)
- [Deployment: PostgreSQL through TTH_DATABASE_URL and the SQLite copy](../../raw/engineering/deployment-postgresql.md)
- [Deployment: values PostgreSQL refuses and SQLite's key high-water mark](../../raw/engineering/deployment-postgresql-copy-values.md)
- [Persistence decision](../decisions/persistence.md)
- [Reclaim sandbox scopes](../requirements/reclaim-sandbox-scopes.md)
- [Project sandbox policies](../requirements/project-sandbox-policies.md)
- [Authenticate with JWT](../requirements/authenticate-with-jwt.md)
- [Host Django ASGI with readiness](../requirements/host-django-asgi-with-readiness.md)
- [Upgrading](upgrading.md)
- [JWT authentication decision](../decisions/jwt-authentication.md)
- [Split services decision](../decisions/split-services.md)
- [Provision sandbox workspaces](../requirements/provision-sandbox-workspaces.md)
- [Customize sandbox images](../requirements/customize-sandbox-images.md)
- [Approved split runtime ownership](../../raw/product/split-service-runtime-ownership.md)
