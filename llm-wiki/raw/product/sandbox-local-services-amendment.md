# Sandbox local services amendment

Approved: 2026-10-26

Amends the project sandbox policy request: a project's sandbox policy can name
TCP services of the host stack that coding agents in its managed sandboxes may
reach.

Motivation: an agent working in a managed sandbox needs a service of the
stack it works for, for example a read-only PostgreSQL login, "exactly like a
local Claude Code can". The sandbox's only exit was its gateway, which admits
public HTTPS hosts only, so the agent could not reach any service on the host.

## Decisions

- Chosen: named local services through the gateway. Rejected: joining the
  sandbox to the stack's network, and running the harness on the host without
  a sandbox.
- A policy lists local services, each a name, a host and a port. The host is
  one the TalkToHarnesses proxy reaches, its loopback included; that is the
  point.
- Inside the policy's sandboxes an agent connects to `<name>:<port>` with any
  TCP client (psql, psycopg, curl).
- Everything the policy does not list stays unreachable, and the sandbox
  otherwise keeps its hard isolation: the agent container stays on its
  internal network.
