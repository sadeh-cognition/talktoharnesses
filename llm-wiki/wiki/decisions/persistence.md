---
type: decision
title: Persistence Decision
status: implemented
audiences:
  - developer
tags:
  - type/decision
  - audience/developer
last_verified: 2026-11-15
verified_against_commit: ce56569699e7a2c6f97e37978bfb28f167816d4e
sources:
  - raw/engineering/adr-0001-persistence.md
  - raw/engineering/deployment-postgresql.md
---

# Persistence Decision

Persistence is mandatory for execution. Canonical conversations, turns, messages, interactions, activities, process records, usage, and the event log live in relational models. Native harness state is not durable truth.

The production implementation uses Django ORM with PostgreSQL or production SQLite. A runtime refuses to execute a turn without a persistence implementation.

The repository's host selects the database at startup: PostgreSQL when `TTH_DATABASE_URL` is set, SQLite at `TTH_DB_PATH` otherwise. Since 2026-11-15 the approved direction for the TTH that Agentbahn's development Compose bundle runs is PostgreSQL, in its own `talktoharnesses` role and database on that bundle's PostgreSQL 17 cluster. Existing data moves with `talktoharnesses_copy_database`, which keeps every primary key because owner-scoped tables reference users by `owner_id = str(user.pk)` without a foreign key, and verifies the copy row by row; the SQLite file stays as the rollback. The cutover of the running bundle is an operator step outside the repository ([Deployment](../operations/deployment.md)).

## Related

- [ADR 0001 source](../../raw/engineering/adr-0001-persistence.md)
- [Deployment: PostgreSQL through TTH_DATABASE_URL and the SQLite copy](../../raw/engineering/deployment-postgresql.md)
- [Deployment](../operations/deployment.md)
- [Persistence and event sequencing](../architecture/persistence-and-event-sequencing.md)
- [Persistent conversations and turns](../capabilities/persistent-conversations.md)
