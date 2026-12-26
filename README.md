# talktoharnesses (TTH)

TalkToHarnesses (TTH) is the proxy service of a split architecture: a
persistence-backed asynchronous facade with authenticated HTTP/SSE APIs that
drives eight harness kinds (Grok, Cursor, Codex, Claude Code, OpenCode, Prime
Agent, Muse Code, Antigravity) through per-kind split services. Each split runs in a Docker
sandbox the proxy spawns on demand and tracks in its database. Each split lives in
its own top-level project directory (`tth-grok` … `tth-antigravity`); shared
wire schemas live in [`tth-types`](tth-types). See [`deploy/README.md`](deploy/README.md)
for the canonical deployment and split-runtime guide.

Accepted architectural decisions live under [`docs/adr/`](docs/adr/). Floor
identities, adapter-owned capabilities, and last-verified notes from all split
projects are aggregated in [`SUPPORTED_HARNESSES.md`](SUPPORTED_HARNESSES.md).
The Obsidian knowledge graph lives in [`llm-wiki/`](llm-wiki/). Operational
detail lives in:

- [`docs/deployment.md`](docs/deployment.md)
- [`docs/upgrading.md`](docs/upgrading.md)
- [`docs/live-testing.md`](docs/live-testing.md)
- [`docs/releasing.md`](docs/releasing.md)
- [`docs/performance.md`](docs/performance.md)
- [`docs/search-retention-transcripts.md`](docs/search-retention-transcripts.md)
- [`docs/http-client.md`](docs/http-client.md)

## Install

Requires Python 3.12+.

```bash
# Core library
pip install talktoharnesses

# Django application surface (SQLite needs FTS5; no database extra)
pip install "talktoharnesses[django]"

# PostgreSQL multi-worker profile (the repository's host: TTH_DATABASE_URL)
pip install "talktoharnesses[django,postgres]"

# Official async HTTP client
pip install "talktoharnesses[client]"

# Full surface
pip install "talktoharnesses[all]"
```

With [uv](https://docs.astral.sh/uv/):

```bash
uv add talktoharnesses
uv add "talktoharnesses[django,postgres]"
uv add "talktoharnesses[all]"
```

Harness CLIs and SDKs belong to the split runtime, not the proxy. Managed
Docker images install them; a split reached through a URL must provide them in
its own environment. Inside a split, the conventional executable is located on
PATH after checking the matching `TALKTOHARNESSES_*_EXECUTABLE` environment
override. Harness configuration does not accept an executable path. The package
never installs, upgrades, or invents arbitrary flags for external CLIs.
Provider SDK/executable versions are accepted when they meet the packaged
compatibility floor for the current platform. Models, modes, and efforts come
from the live CLI.

OpenTelemetry's API is a core dependency of the library and is a no-op without
an SDK; there is no package-owned `otel` extra. The host process and directly deployed split
services export traces, metrics, and logs by default — set
`OTEL_EXPORTER_OTLP_ENDPOINT=false` (or `0`) to opt out, any other value to
choose the OTLP/HTTP collector endpoint (unset means
`http://localhost:4318`). Managed project sandboxes disable split telemetry
with `OTEL_SDK_DISABLED=true` and do not receive host collector credentials.

The proxy (`host/settings.py`) loads an env file with python-dotenv
before reading any setting: `TTH_ENV_FILE` if set, else agentbahn's own
override `AGENTBAHN_ENV_FILE`, else `~/.config/agentbahn/env` (shared with
agentbahn so both services point at the same collector), else `.env` in the
repo root. A missing file is fine, and
variables already in the process environment take precedence.
`deploy/run-proxy.sh` picks the file the same way, reads it for its own
settings, and mounts it into the container for the proxy to load. There the
image's data paths win over the file, and telemetry stays off: the image has
no OpenTelemetry SDK.

## Quick start

The proxy always runs in its image (`deploy/proxy.Dockerfile`), next to the
sandboxes it creates on the host's Docker daemon:

```bash
make backend        # deploy/run-proxy.sh: build tth-proxy:dev, (re)start container tth
make backend-logs   # follow its output
make backend-stop   # stop it; turns in flight keep running for the next start
```

[`deploy/run-proxy.sh`](deploy/run-proxy.sh) serves `http://127.0.0.1:8010/api/v1/`
and mounts what the image needs at the host's own paths: the Docker socket,
the project roots (`TTH_SANDBOX_MOUNT_ROOTS`, default `$HOME/dev`) and the
directory of every harness login it finds under `$HOME`. The database, log,
keys and sandbox state live in `TTH_DATA_DIR` (default
`$HOME/.local/state/tth`, outside the project roots), and the API token of
user `local` is written to `$TTH_DATA_DIR/token/local`. API key variables set
in your shell or the env file are passed on. Rerunning it rebuilds the image
and recreates the container when the image or its settings changed: a new
login, mount root or key is picked up by running it again. The first start
with an empty `TTH_DATA_DIR` copies the database of the proxy that ran on the
host before (`host/db.sqlite3`) and removes the scope containers it left (their
volumes stay); tokens it issued with its development key must be reissued, as
the script prints. The script's header lists its variables; for Compose
and other hosts, see
[Running the proxy in a container](deploy/README.md#running-the-proxy-in-a-container).
Split images are built on first use; `deploy/build-splits.sh latest <kind>`
builds them ahead of time.

To run without Docker, on native Windows for example, and without any sandbox,
see [Running without sandboxes](deploy/README.md#running-without-sandboxes).

### The Django application

The image serves the `host/` project, which installs the Django app like this.
An application that embeds TTH the same way runs it in a container too: the
proxy needs the Docker socket and the mounts above.

```python
# settings.py
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.contenttypes",
    "django.contrib.auth",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "talktoharnesses.django",
    # ...
]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]
STATIC_URL = "static/"
TALKTOHARNESSES_JWT_SIGNING_KEY = "replace-with-a-secret-at-least-32-bytes"
```

`host/settings.py` stores its data in SQLite (`TTH_DB_PATH`, default
`host/db.sqlite3`) unless `TTH_DATABASE_URL` names a PostgreSQL database
(`postgres://user:password@host:port/name?connect_timeout=10`).
`manage.py talktoharnesses_copy_database --source host/db.sqlite3` moves an
existing SQLite database into a migrated, empty PostgreSQL one, keeping every
key, and verifies the copy; see
[Moving from SQLite to PostgreSQL](docs/deployment.md#moving-from-sqlite-to-postgresql).

```python
# host/asgi.py
from django.core.asgi import get_asgi_application
from talktoharnesses.django.asgi import talktoharnesses_lifespan

application = talktoharnesses_lifespan(get_asgi_application())
```

```python
# host/urls.py
from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/v1/", include("talktoharnesses.django.api.urls")),
]
```

### Provision a client token

TTH does not expose a login or initial token-issuance endpoint. An operator must
issue the initial token inside the trusted TTH Django host and provide it to the
remote client through its secret configuration; `deploy/run-proxy.sh` already
writes one for user `local`. Run management commands through the container's
entrypoint, so they run as `HOST_UID` rather than root. For example, with
Django's default user model, create a dedicated client user and print its token:

```bash
docker exec tth /app/deploy/proxy-entrypoint.sh manage shell -c '
from django.contrib.auth import get_user_model
from talktoharnesses.django.auth import issue_token_sync

user, _ = get_user_model().objects.get_or_create(username="example-client")
print(issue_token_sync(user).token)
'
```

For deployment scripts, `talktoharnesses_issue_token` does the same idempotently:
it creates the service user (`--username`, default `agentbahn`) with an unusable
password if needed, and reuses the current token (from `--current-token-file`,
else the `TALKTOHARNESSES_API_TOKEN` variable, else the `--output-file`) while it
authenticates for that user and expires no sooner than `--min-valid-days`
(default 7) from now. A current token that was replaced since (rotated
through the API, or reissued through the admin) is left alone while the
replacement is valid, so the client holding it keeps working: the command
warns and prints `"replaced": true` without a token. Only the token the client
reads counts for that (the `--output-file` one when given, so a missing file
always gets a token), and never one that still authenticates. Otherwise, or with
`--force`, it issues a new one. It prints `{"username", "token",
"expires_at", "reused"}` as JSON; with `--output-file PATH` it writes only
the bare token to `PATH` (mode 0600, replaced atomically) and leaves `token`
out of the output:

```bash
docker exec tth /app/deploy/proxy-entrypoint.sh manage \
  talktoharnesses_issue_token --output-file /var/lib/tth/token/example-client
```

Treat the printed value as a secret. Pass it as a bearer token:

```bash
export TTH_API_TOKEN="replace-with-the-issued-token"
curl -H "Authorization: Bearer ${TTH_API_TOKEN}" \
  http://127.0.0.1:8010/api/v1/harnesses
```

Or provide it to the official HTTP client:

```python
import os

from talktoharnesses.client import AsyncTalkToHarnessesClient


async def list_harnesses():
    async with AsyncTalkToHarnessesClient(
        "http://127.0.0.1:8010/api/v1/",
        token=os.environ["TTH_API_TOKEN"],
    ) as client:
        return await client.list_harnesses(limit=100)
```

Applications embedded in the TTH Django host can instead call
`talktoharnesses.django.auth.issue_token(user)` directly. Only one token is
active per Django user, so issuing another token invalidates the previous one.
An authenticated client can use `rotate_token()`, but must persist the returned
replacement token itself. The JWT signing key must be at least 32 bytes and
must not equal `SECRET_KEY`.

When the standard Django admin is installed, TTH also registers an **API
tokens** admin. Create a host administrator with `docker exec -it tth
/app/deploy/proxy-entrypoint.sh manage createsuperuser`, then open `/admin/talktoharnesses/apitoken/add/` to select an
active Django user and generate its client token. The raw token appears only on
the immediate success page; copy it into the client's secret configuration
before leaving the page.

Client authentication does not choose the split deployment boundary. Every
immutable project policy revision, provider, and mount set gets an isolated
Docker sandbox on demand. Harness configurations must reference a saved
`sandbox_policy` (`id` and `revision`); see [`deploy/README.md`](deploy/README.md).

## Cursor model selectors

Cursor model parameters use the existing string-valued `model` field; there is
no separate provider-neutral parameter object. The accepted forms are:

```text
model-id
model-id[key=value,...]
```

For example, a Cursor harness can set its session baseline with:

```json
{
  "kind": "cursor",
  "working_directory": "/workspace",
  "model": "composer-2.5[fast=false]",
  "mode": "ask"
}
```

The `model` field on `POST /conversations/{conversation_id}/turns` accepts the
same syntax for a one-turn override:

```json
{
  "prompt": "Review this change",
  "model": "gpt-5.6-sol[context=272k,reasoning=high,fast=false]"
}
```

Parameter names and values are case-sensitive, model-specific, and validated
against the options advertised by the active Cursor release. Whitespace around
the selector, IDs, and values is ignored; duplicate keys, empty keys or values,
and commas or brackets inside values are invalid. `auto` selects Cursor's
default model. Parameters omitted from a selector retain the values Cursor
advertises after selecting that model.

`HarnessConfiguration.model` establishes the baseline for create and resume.
After a turn-level override, the next turn without a `model` restores that
baseline. Model selectors do not change the separately configured Cursor
workflow `mode` (`agent`, `plan`, or `ask`). Invalid selectors fail before the
prompt is sent.

Set `yolo: true` on a harness to suppress approval prompts through
provider-native mechanisms. No approval interaction or audit is published,
and package allow/deny rules do not participate. Structured questions remain
interactive. Yolo does not change model, workflow mode, workspace roots,
sandbox selection, or provider hard denials. It is fixed at harness creation
and applies to both new and resumed sessions.

Set `mcp_servers` on a harness to attach streamable HTTP MCP servers to every
new and resumed session. Each entry names a short identifier, an absolute
`http(s)` URL, and optional request headers; only HTTP transports are accepted
because splits run in sandboxes. Claude Code, Cursor, Grok, Codex, OpenCode,
Muse Code and Antigravity support the field (see `supports_mcp_servers` in each split's
compatibility data); Prime Agent fails probe, start, and resume with
`provider_incompatible` when servers are configured. Muse Code
reads servers from its settings file, so its split renders a private
`XDG_CONFIG_HOME` per host with the servers merged over the saved settings and
links to the sandbox's virtual credential and trust files. Managed sandboxes
admit only HTTPS destinations allowed by the project policy. MCP servers are
the exception: the agent sees only an opaque gateway URL, and a relay in the
proxy process forwards those requests to the configured URL with its headers,
so header credentials stay out of the sandbox. The relay runs in the proxy's
container, where `127.0.0.1` is the container itself, so it sends requests for
a loopback URL (`localhost`, `127.0.0.1`, `::1`) to `host.docker.internal`,
which `deploy/run-proxy.sh` maps to the proxy's machine, keeping the original
`Host` header. On native Linux that address is the Docker bridge, so a server
listening only on `127.0.0.1` stays unreachable: it must also listen on the
bridge address (or `0.0.0.0`). MCP URLs carrying userinfo or a query string are
rejected.

A project policy can also name local services, TCP endpoints the proxy
reaches (its loopback included) that its sandboxes may use, such as a
read-only database login:

```json
"local_services": [{"name": "pg", "host": "localhost", "port": 5432}]
```

Inside the policy's sandboxes an agent connects to `pg:5432` with any TCP
client (`psql "host=pg port=5432 ..."`, psycopg, curl). The gateway answers to
each service name on the sandbox's internal network, listens on that network
only and admits only the sandbox's agent container, and pipes each connection
over a Unix socket in its private state to a relay in the proxy process, which
connects to `host:port`. Nothing the policy does not list becomes reachable.
In the proxy's container a loopback host goes to `host.docker.internal`, with
the same native Linux caveat as MCP servers. The service's own login governs
what the agent may do there; any credentials it needs are given to the agent.
Names are single lowercase DNS labels, and names and ports are unique within
a policy (ports 8080 and 8081 are the gateway's). A policy with local services
needs a gateway image built with the feature (rebuild `tth-policy-gateway`
with `deploy/build-splits.sh`); an older one fails preparation with
`gateway_outdated`.

## Development

```bash
uv sync --extra host    # django, client and gateway: what host/ runs with
make backend            # the proxy in its container (see Quick start)
uv run ruff check .
uv run ruff format --check .
uv run pyrefly check
uv run pytest -n auto --maxprocesses=4 --dist=worksteal \
  --ignore=tests/live --ignore=tests/performance \
  --cov=talktoharnesses --cov-fail-under=91
uv lock
```

## Build

```bash
uv build --no-sources
```

## Versioning

Versions use CalVer (`YYYY.M.PATCH`). Pre-releases remain `*.devN` until the
stable Phase 12 publication gate passes.
