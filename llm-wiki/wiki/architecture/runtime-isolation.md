---
type: architecture
title: Runtime Isolation Architecture
status: implemented
audiences:
  - developer
tags:
  - type/architecture
  - audience/developer
last_verified: 2026-09-25
verified_against_commit: 3643af2
---

# Runtime Isolation Architecture

One managed runtime per active conversation holds native session state. HTTP handlers never own that lifetime. Durable ownership lives in the database.

The runtime's process lives in the kind's split service: the proxy's `RemoteProcessHandle` mirrors it from process SSE frames and terminates it over HTTP. The split's own supervisor keeps the previous guarantees (no shell, session groups, Windows job objects, capped redacted stderr). This runs inside the split's proxy-managed container. Its immutable project policy revision, provider, and writable mounts determine the scope. Existing sessions resume in their original scope; policy changes apply to new sessions.

SQLite deployments must run a single live proxy supervisor. PostgreSQL workers claim conversations with leases and notifications. A live split session is not transferred between running workers; a proxy that restarts may reattach to a split session that outlived it, from the committed frame cursor ([ADR 0008](../../raw/engineering/adr-0008-split-session-reattach.md)). Since 2026-11-12 that holds for a graceful restart too: shutdown detaches from a turn in flight instead of closing its session, recovery reattaches before it prepares any sandbox, and a sandbox whose split holds sessions is not replaced ([ADR 0009](../../raw/engineering/adr-0009-proxy-restart-keeps-turns.md), [Split session reattach decision](../decisions/split-session-reattach.md)). API and worker execution may share a process.

A worker that loses its lease, typically because the host slept past it,
stops claims and lets go of its runtimes without shutting the runtime
manager down: since 2026-11-12 a turn in flight is detached, as at
shutdown, and nothing is written without the lease; every other runtime
is closed. The heartbeat retries the lease each renewal interval; once reacquired,
the worker expires the conversation leases still held under its id,
recovers expired conversations as at startup (reattaching to the turns it
let go of) and then resumes claims, unless shutdown began meanwhile. Until then a started service refuses
new turns, steers, interrupts, and harness switches with
`503 worker_unavailable` and a `Retry-After` of the renewal interval; replays
of accepted idempotency keys still succeed. Internal
`worker_lease_unavailable` errors keep their 409 mapping. Implementation:
`src/talktoharnesses/application/worker_coordinator.py`,
`src/talktoharnesses/runtime/split_sessions.py` (`SplitSessions.let_go`,
`detach_continuing`), `src/talktoharnesses/runtime/manager.py` (`close_all`), `src/talktoharnesses/application/command_processor.py`
(`let_go_of_all`), and
`src/talktoharnesses/django/api/errors.py`. Tests:
`tests/unit/application/test_worker_coordinator.py` (reacquisition, shutdown
during reacquisition), `tests/unit/application/test_service.py`,
`tests/unit/django/test_api.py`, and `tests/unit/django/test_api_errors.py`.

The recorded commit is the inspected baseline; these policy boundaries are
implemented in the associated uncommitted worktree changes.

## Related

- [Isolated harness runtimes](../capabilities/isolated-harness-runtimes.md)
- [Runtime isolation decision](../decisions/runtime-isolation.md)
- [Split session reattach decision](../decisions/split-session-reattach.md)
- [Host Django ASGI with readiness](../requirements/host-django-asgi-with-readiness.md)

- [Project sandbox policies](../requirements/project-sandbox-policies.md)
