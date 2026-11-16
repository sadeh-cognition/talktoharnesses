# Deployment: values PostgreSQL refuses and SQLite's key high-water mark

Snapshot date: 2026-11-16

This source snapshots the "Moving from SQLite to PostgreSQL" section of
`docs/deployment.md` after a review of `talktoharnesses_copy_database` against
the live 2.19 GB SQLite database. It supplements
[the PostgreSQL deployment source](deployment-postgresql.md) without rewriting
it. The review found 120 `talktoharnesses_tool.tool_name` values longer than
PostgreSQL's `varchar(255)` (up to 4994 characters, Codex shell commands
written before `limit_tool_name`), which made the copy roll back, and that the
sequences restarted at the largest key left rather than at SQLite's
`AUTOINCREMENT` high-water mark.

---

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

