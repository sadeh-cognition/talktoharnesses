# Deployment and operations

Operational guide for hosting the `talktoharnesses` proxy behind a Django ASGI
process. The proxy always runs in a container: the `tth-proxy` image
(`deploy/proxy.Dockerfile`), started on one machine by `deploy/run-proxy.sh`
(`make backend`) or by a Compose file such as Agentbahn's. It drives the
host's Docker daemon through the mounted socket, and every harness kind runs
its split in a sandbox the proxy creates there. See the canonical
[`deploy/README.md`](../deploy/README.md) for the mounts and variables,
building the split images, and proxy-managed Docker sandboxes. The project
does not provide systemd units, Helm charts, or reverse-proxy templates.

## Host settings

Required:

- `INSTALLED_APPS` includes `talktoharnesses.django` (plus Django auth/contenttypes).
- `TALKTOHARNESSES_JWT_SIGNING_KEY`: at least 32 bytes, must not equal `SECRET_KEY`.
- Database configured for either SQLite (FTS5 required) or PostgreSQL.

Optional:

- `TALKTOHARNESSES_TOKEN_TTL`: positive `timedelta` for issued JWT lifetime.
- Swappable Django user model is supported; `owner_id` is derived only from the
  authenticated user. Globally unique IDs never bypass owner filtering.

## Database profiles

- **SQLite**: no database extra. Requires FTS5. Strict single-live-supervisor
  deployment profile — do not run multiple workers against one SQLite database.
- **PostgreSQL**: install `talktoharnesses[django,postgres]` (Psycopg 3). This is
  the multi-worker / recommended production profile. Fencing and failover are
  package-owned; they do not make SQLite multi-worker safe.

The repository's own host (`host/settings.py`) uses PostgreSQL when
`TTH_DATABASE_URL` is set, for example
`postgres://talktoharnesses:<password>@127.0.0.1:5433/talktoharnesses?connect_timeout=10`.
It accepts `postgres://` and `postgresql://`, percent-decodes the user,
password, host and database name, passes the query parameters (libpq
parameters such as `sslmode` or `connect_timeout`) to the driver as `OPTIONS`,
and refuses any other scheme. The PostgreSQL LISTEN connection uses the same
options. Unset or blank, the host keeps SQLite at `TTH_DB_PATH` (default
`host/db.sqlite3`) with `transaction_mode: IMMEDIATE`. The `host` extra
includes the `postgres` extra; the `tth-proxy` image installs neither and sets
`TTH_DATABASE_URL` blank, so a URL in an env file it mounts (such as
Agentbahn's) leaves it on its own SQLite file.

Run migrations once before starting workers. The image's `serve` command
does this before it serves; elsewhere run them through the entrypoint:

```bash
docker exec tth /app/deploy/proxy-entrypoint.sh manage migrate
```

The package itself never runs migrations automatically.

### Moving from SQLite to PostgreSQL

`manage.py talktoharnesses_copy_database --source <sqlite path>` copies a
SQLite database into the `default` database, which must be PostgreSQL,
migrated and empty. It keeps every primary key: about ten tables store
`owner_id = str(user.pk)` without a foreign key, so `dumpdata`/`loaddata` or a
copy through the API, which renumber, would detach those rows from their
owners.

1. Preflight: the applied migrations must match on both sides, the target's
   model tables must be empty apart from the content types and permissions
   `migrate` creates, and the source must pass `PRAGMA integrity_check`. The
   source is opened read-only. The source must also hold no value PostgreSQL
   refuses but SQLite keeps: text longer than a `CharField`'s `max_length`, or
   a NUL character in text or JSON. The command names each such column with
   its count and example keys, and writes nothing. The one exception is
   `talktoharnesses_tool.tool_name`: names written before `limit_tool_name`
   existed (shell commands of up to several thousand characters) are shortened
   to 255 characters the way new writes are, and the preflight prints how many.
2. Copy, in one target transaction: truncate every model table, copy every
   model's rows (M2M tables included) in primary-key batches with their keys
   and timestamps (`auto_now_add` does not restamp them), and reset the
   sequences. Each sequence continues after SQLite's `AUTOINCREMENT`
   high-water mark (`sqlite_sequence`) when that is above the largest key left,
   so the key of a deleted user, which owner-scoped rows may still hold, is
   never issued again. The SQLite FTS5 index has no model and is not copied;
   PostgreSQL computes `search_vector` itself. The worker lease is not copied:
   it is the SQLite supervisor's.
3. Verify, after the commit: every table's row count, every row field by
   field as Python values (the target fetched by key per source batch, shortened
   tool names compared shortened), and
   every document's `search_vector`. It prints one line per table and exits
   non-zero on any mismatch.

`--verify-only` repeats the verification without copying, for example right
before the proxy takes traffic on PostgreSQL. `--chunk-size` (default 2000)
sets the batch size. Stop the proxy before copying so the source does not
change, keep the SQLite file as the rollback (unset `TTH_DATABASE_URL` and
restart), and note that what the proxy writes to PostgreSQL afterwards does
not carry back.

```bash
TTH_DATABASE_URL=postgres://... uv run --extra host python host/manage.py migrate
TTH_DATABASE_URL=postgres://... uv run --extra host python host/manage.py \
  talktoharnesses_copy_database --source host/db.sqlite3
```

## ASGI composition

Wrap the Django ASGI application so one service/worker composition owns the
process lifespan:

```python
from django.core.asgi import get_asgi_application
from talktoharnesses.django.asgi import talktoharnesses_lifespan

application = talktoharnesses_lifespan(get_asgi_application())
```

Include API routes:

```python
from django.urls import include, path

urlpatterns = [
    path("api/v1/", include("talktoharnesses.django.api.urls")),
]
```

The image serves `host.asgi:application` with Uvicorn on `0.0.0.0:$TTH_PORT`
inside the container. Publish the port on loopback (`-p 127.0.0.1:8010:8010`)
unless the host intentionally terminates TLS elsewhere.

Lifespan startup failure is reported to the ASGI server so traffic is not served
without a worker. Use:

- `GET /api/v1/health` — liveness, and when the process started (`started_at`)
- `GET /api/v1/ready` — generic readiness (fails closed when lifespan/startup is incomplete)

Graceful termination, within the shared shutdown budget, closes the idle
runtimes and detaches from those whose turn is in flight: such a turn keeps
running in its sandbox for the proxy that starts next
([ADR 0009](adr/0009-proxy-restart-keeps-turns.md)).

## Split services and capacity

Runtime capacity is fixed at 20 concurrent managed runtimes per process. Create
owner-scoped harness configurations through the public API/facade. Harness
configuration rejects executable paths. The proxy spawns every kind's Docker
sandbox on demand the first time its endpoint is resolved: a missing image is
built locally from the repository's per-kind build context, the container is
started and health-checked, and the sandbox is recorded in the
`talktoharnesses_sandbox` table (kind, container, image, port, base URL, split
token, status). After a proxy restart the persisted token lets the proxy
reattach to its running containers instead of recreating them. Pre-building
images with `deploy/build-splits.sh` avoids the first-use build wait; while a
build or boot is still in progress a request fails with `sandbox_preparing`
(retry shortly), and unrecoverable sandbox failures surface as
`sandbox_unavailable` with an actionable message (Docker unreachable, build
failed, missing credential file, port in use, no free Docker network address
ranges, or health timeout). Other unexpected startup failures surface as
`runtime_start_failed`; the server log has the details. Background
readiness probing never spawns or builds — it only reattaches to sandboxes
that are already running.

A host can also run harnesses without Docker or any sandbox, natively on
Windows too, with `TTH_SANDBOX_BACKEND=none`: see
[ADR 0011](adr/0011-hosts-without-sandboxes.md) for what that gives up and
`deploy/README.md` (Running without sandboxes) for how.

The per-sandbox split token is stored in the clear in the proxy database; it
guards loopback-only traffic between the proxy and its containers, which share
the same trust domain.

CLI and SDK discovery belongs to the split service. The sandbox image contains
the CLI or SDK and the proxy forwards the configured credential environment.
The proxy does not store provider credentials.

## Authentication

- Issue tokens with trusted in-process `talktoharnesses.django.auth.issue_token(user)`,
  or with `docker exec tth /app/deploy/proxy-entrypoint.sh manage
  talktoharnesses_issue_token [--username agentbahn] [--output-file PATH]`
  (the image's `serve` runs it when `TTH_TOKEN_OUTPUT_FILE` is set), which creates the service user if needed and reuses its
  current token while it stays valid for `--min-valid-days` (see the README).
  With `TTH_TOKEN_OUTPUT_FILE` set, any running host, in a container or not,
  keeps that file's token valid itself.
- Hosts with the standard Django admin installed can issue a token from
  `/admin/talktoharnesses/apitoken/add/`. The form selects an active Django user
  and shows the raw token only on the immediate success page.
- Treat the Django `talktoharnesses.add_apitoken` permission as highly
  privileged: it can replace the API credential of any active Django user and
  act as that user's TTH API identity.
- One active token per user; rotation/revocation invalidate prior JTIs.
- Do not commit signing keys. Do not add login, OAuth, or credential-storage flows
  in this package.
- Client authentication is separate from proxy-to-split authentication. URL
  override isolation is owned by the split operator; managed Docker splits use
  the restrictions documented in [`deploy/README.md`](../deploy/README.md).

## Retention cleanup

Schedule externally, through the container's entrypoint:

```bash
docker exec tth /app/deploy/proxy-entrypoint.sh manage talktoharnesses_cleanup
# Read-only aggregate preview across owners:
docker exec tth /app/deploy/proxy-entrypoint.sh manage talktoharnesses_cleanup --dry-run
```

Retention uses each owner's configured calendar-month policy (default six months).
Workspace files and provider-native sessions are never deleted by this command.
See [`search-retention-transcripts.md`](search-retention-transcripts.md) for
policies, exemptions, preview, ranked search, and transcript import/export.

## Observability

`opentelemetry-api` is a core dependency and remains a no-op without host
configuration. Install and configure your chosen SDK and exporters in the host
process. Instrumentation stays secret-safe and low-cardinality; there is no
package-owned SDK, exporter, collector, or `otel` extra.

## Operator checks

- Database connectivity and migrations applied
- `/health` and `/ready` after lifespan start
- Configured harness probes succeed for intended platforms
- Logs/metrics destination owned by the host
- Backup of the relational database before upgrades
- Proxy shutdown drains owned tasks; managed split containers intentionally
  remain running for reuse

## Recovery limits

Document these plainly to operators:

- Ambiguous delivery becomes `outcome_unknown` and is never retried.
- A failed worker's live process/stdio is not adopted by another worker.
- Uncommitted provider bytes may be lost.
- Native resume may fall back to a canonical retained handoff.
- A turn in flight when the proxy stops, gracefully or not, continues if the
  proxy comes back within `TTH_SPLIT_DETACH_GRACE_SECONDS` (default 120, set
  in the split container environment) of its stop: the split keeps the
  detached session, and recovery reattaches from the committed frame cursor
  before it prepares any sandbox. Otherwise, or when the sandbox is gone,
  recovery fails the turn at once as `outcome_unknown` with reason
  `turn_lost_on_restart`: a native resume opens a fresh split session, which
  never continues a turn begun before it. The next turn resumes natively.
  A graceful stop still closes idle sessions and releases the worker lease.
- A proxy that loses its worker lease while it runs (a host that slept past
  30 seconds) lets go of its turns the same way and reattaches to them once
  it has the lease back. A proxy whose event stream to a split drops mid-run
  (a gateway restart, a connection reset) reopens it after the last frame it
  read, asking again for about 24 seconds, and settles the turn only when
  the split no longer has the session.
- A sandbox that a restart outdated (a rebuilt harness or gateway image,
  changed managed configuration) is replaced only once its split holds no
  session. Until then the sessions in it keep running, and a new session
  there waits: its start fails with the retryable `sandbox_preparing` and
  is tried again.
- SQLite has no multi-worker takeover.
- Abandoned provider-native sessions are not deleted remotely.
