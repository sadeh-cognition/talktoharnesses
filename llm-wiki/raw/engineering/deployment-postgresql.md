# Deployment: PostgreSQL through TTH_DATABASE_URL and the SQLite copy

Snapshot date: 2026-11-15

This source snapshots the database section of `docs/deployment.md` after the
repository's host gained `TTH_DATABASE_URL` and the
`talktoharnesses_copy_database` command. It supplements
[the engineering deployment source](deployment.md) and
[the proxy-container snapshot](deployment-proxy-container.md) without
rewriting them.

The change implements an approved task: TTH, which runs as the `tth` service of
Agentbahn's development Compose bundle against a SQLite file of about 2 GB,
moves to a `talktoharnesses` role and database in that bundle's PostgreSQL 17
cluster, configured through `TTH_DATABASE_URL`, while SQLite stays the default
when the variable is unset. The copy must keep every primary key, skip the
FTS5 tables and the SQLite worker lease, and be verified field by field before
the cutover.

---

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
includes the `postgres` extra; the `tth-proxy` image installs neither.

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
   source is opened read-only.
2. Copy, in one target transaction: truncate every model table, copy every
   model's rows (M2M tables included) in primary-key batches with their keys
   and timestamps (`auto_now_add` does not restamp them), and reset the
   sequences. The SQLite FTS5 index has no model and is not copied;
   PostgreSQL computes `search_vector` itself. The worker lease is not copied:
   it is the SQLite supervisor's.
3. Verify, after the commit: every table's row count, every row field by
   field as Python values (the target fetched by key per source batch), and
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
