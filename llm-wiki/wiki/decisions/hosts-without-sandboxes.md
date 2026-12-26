---
type: decision
title: Hosts Without Sandboxes Decision
status: implemented
audiences:
  - developer
tags:
  - type/decision
  - audience/developer
last_verified: 2026-12-25
verified_against_commit: 9048be7
sources:
  - raw/engineering/adr-0011-hosts-without-sandboxes.md
---

# Hosts Without Sandboxes Decision

An operator may run every harness of a host without a sandbox, and so without
Docker and natively on Windows, with `TTH_SANDBOX_BACKEND=none`. Docker
sandboxes stay the default. The product owner asked for it on 2026-12-25,
which supersedes, for such hosts only, the rejection of an unsandboxed host
harness recorded on 2026-10-26.

Each kind's split is then a local process of the proxy's user
(`src/talktoharnesses/remote/local_splits.py`), driven through the same split
API. Agents have that user's full access; approvals still work. A harness that
names a sandbox policy is refused rather than run without it, splits end with
the proxy, and a split inherits an allow-list of session variables
(`src/talktoharnesses/remote/local_environment.py`), never the proxy's secrets.

`tth-harness` reaches model providers through a loopback form of the provider
relay (`LoopbackProviderRelay` in `src/talktoharnesses/remote/provider_relay.py`).

A kind runs on Windows once its compatibility manifest lists `win32`: Claude
Code, Codex, OpenCode and `tth-harness` so far, each after one real turn on
2026-12-25.
There a Job Object holds each CLI's process tree
(`shared/windows_job.py`, the same file in every split that starts processes).
`python host/manage.py talktoharnesses_login <kind>` signs a harness in with its
own CLI in the operator's terminal (`LocalSplits.login_command`).
Tests: `tests/unit/remote/test_local_splits.py`, `tests/test_provider_relay.py`,
`tth-opencode/tests/runtime` (the supervisor all CLI kinds share) and
`tth-harness/tests`, which the Runtime OS gate runs on Linux, macOS and
Windows, and `tests/unit/django/test_asgi.py`.

The recorded commit is the inspected baseline; the mode itself came with the
commit that added this page.

## Related

- [ADR 0011 source](../../raw/engineering/adr-0011-hosts-without-sandboxes.md)
- [Runtime isolation decision](runtime-isolation.md)
- [Split session reattach decision](split-session-reattach.md)
- [Deployment](../operations/deployment.md)
