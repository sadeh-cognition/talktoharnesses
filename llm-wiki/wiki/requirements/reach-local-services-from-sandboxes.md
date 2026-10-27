---
type: requirement
title: Reach local services from sandboxes
status: implemented
audiences:
  - product
  - developer
tags:
  - type/requirement
  - capability/runtime
  - status/implemented
last_verified: 2026-10-26
verified_against_commit: a1128880f56bb59dab638d38d7b62931a24504a0
sources:
  - raw/product/sandbox-local-services-amendment.md
  - raw/product/project-sandbox-policies.md
---

# Reach local services from sandboxes

## Intent

A coding agent in a managed sandbox reaches named TCP services of the host
stack, such as a read-only PostgreSQL login, the way a coding agent running
directly on the host can, while the sandbox otherwise keeps its hard
isolation. The product owner chose named local services through the gateway
over joining the stack's network or running the harness on the host without
a sandbox. See the
[approved amendment](../../raw/product/sandbox-local-services-amendment.md).

## Current behavior

`SandboxPolicy.local_services` is a tuple of `LocalService(name, host, port)`
in `tth_types.sandbox`, stored with each immutable policy revision. `name` is
one lowercase DNS label without dots, the sandbox's hostname for the service;
names that resolvers read as an IPv4 number (all digits, `0x...`),
`localhost`, the gateway's host label `tth-gateway` and the scope container
prefix `tth-scope-` are refused. `host` is a hostname (underscores admitted,
since only the proxy resolves it) or an IP literal the proxy connects to,
loopback included; it is lowercased and an IP literal normalized. `port` is
1 to 65535 and not the gateway's own 8080 or 8081. Names and ports must be
unique within a policy, since one gateway address serves every service. A
policy without local services serializes without the field, in stored
revisions, API responses and the gateway configuration, so existing
revisions, scope names and older gateway images are unaffected.

A policy revision's services reach its sandboxes in three hops:

1. The gateway joins the scope's internal network with the aliases
   `tth-gateway.invalid` and every service name, so the split container
   resolves `<name>` to the gateway through Docker's network DNS.
2. The gateway reads the services from its configuration's revision and
   listens for each on its own scope-network address at the service's port,
   never on `0.0.0.0`, since it is also on its egress network. It finds that
   address as the interface whose subnet holds the split's address, which the
   configuration already carries. It closes connections from any address but
   the split's, and pipes the rest to `/state/services/<name>.sock` in its
   private state directory.
3. A relay in the proxy process (`remote/service_relay.py`) serves one Unix
   socket per service at `<scope state>/services/<name>.sock` (directory
   0700, sockets 0600) and opens a TCP connection to `host:port` for each
   connection. In the proxy's container a loopback host is sent to
   `host.docker.internal`, as the MCP relay does. A failed connect closes the
   agent's connection and logs `local_service_unavailable` with the policy,
   service name and upstream host and port only. A long state path's socket
   is bound through a directory descriptor closed before the relay serves, so
   the relay leaves the socket files to its own stop instead of asyncio's
   cleanup: before 2026-10-27, Python 3.13 stat'ed the stale
   `/proc/self/fd/<n>/<name>.sock` address, and when a file had taken that
   descriptor number the relay failed with `NotADirectoryError`, the scope's
   preparation failed, and the probe reported `provider_incompatible`.

Bytes pass both ways unchanged, with a half-close passed on, so any TCP
protocol works. The split's `NO_PROXY`/`no_proxy` list every service name, so
clients that honor `HTTPS_PROXY` (HTTPS APIs, gRPC) connect to the service
directly instead of asking the gateway for a tunnel it would deny.
Preparation starts the relay after the gateway runs, and a proxy that
restarts under a running sandbox starts it again when it reattaches, under
the scope lock (skipped while a preparation or removal holds it); removing
the scope's containers stops it. A relay whose socket files another proxy
process replaced is restarted on the next preparation or reattach. A gateway
image is only built when missing, and an image built before local services
would refuse such a configuration, so a policy with local services fails
preparation with `sandbox_unavailable`, reason `gateway_outdated`, on a
gateway image without the `io.talktoharnesses.gateway-features=local-services`
label that `deploy/gateway.Dockerfile` sets. The gateway, which holds no
capabilities, listens on a service's port below 1024 because Docker sets
`net.ipv4.ip_unprivileged_port_start=0` in every container's network
namespace. A gateway that cannot listen for its services (no scope interface,
a failed bind) logs `local_services_unavailable` and serves everything else;
it does not wait for open service connections when it stops.

Adding or removing services saves a new policy revision, and every revision
gets its own scope, so its sandboxes start with a gateway whose listeners and
aliases match it.

## Gap

The relay forwards whatever the service accepts: TalkToHarnesses enforces no
protocol or credential rules on it, so a read-only service needs a read-only
login, and the policy author decides what the agent may do there. Credentials
for the service travel through the sandbox (in the agent's connection
string), unlike provider and MCP credentials. On native Linux a proxy in a
container reaches a host loopback service only when the service also listens
on the Docker bridge address, as for the MCP relay. The gateway finds its
scope address by IPv4 interface ioctls; scope networks are IPv4 only. No
provider live gate drives a harness to a local service; the Docker gate
connects from the split container directly.

## Acceptance criteria

- A policy lists local services by name, host and port; the host may be the
  proxy's loopback.
- Inside the policy's sandboxes, a TCP client connecting to `<name>:<port>`
  reaches `host:port` as the proxy sees it.
- Ports and hosts the policy does not list, the gateway's loopback relay
  ports and the host itself stay unreachable from the sandbox, and the split
  container stays on its internal network.
- A policy without local services serializes, hashes and scopes exactly as
  before the field existed.

## Implementation evidence

`tth-types/src/tth_types/sandbox.py` (`LocalService`,
`SandboxPolicy.local_services`), `tth-types/src/tth_types/errors.py`
(`gateway_outdated`), `src/talktoharnesses/gateway/server.py`
(`serve_local_services`, `scope_address`, `bridge_to_unix_socket`),
`src/talktoharnesses/gateway/streams.py` (`splice`),
`src/talktoharnesses/gateway/routes.py` (`service_socket`),
`src/talktoharnesses/remote/service_relay.py`,
`src/talktoharnesses/remote/isolated_sandbox.py` (aliases, image label,
relay start on preparation and reattachment),
`src/talktoharnesses/remote/scope_layout.py` (relay stop),
`src/talktoharnesses/remote/docker_ops.py` (`rewrite_loopback_host`) and
`deploy/gateway.Dockerfile`. The recorded commit is the inspected baseline;
this page describes the associated uncommitted worktree changes.

## Test evidence

`tth-types/tests/test_sandbox.py` covers the field validation, distinct names
and ports, and a revision without services serializing to the exact JSON
from before the field. `tests/unit/remote/test_service_relay.py` pipes bytes
both ways over the relay's socket to a TCP echo service (a long state path
included, also with its closed bind descriptor reused by a file, which fails
on Python 3.13 without the fix), replaces the relay when the services change, closes the
connection and logs only the coordinates when the service is down, and sends
a loopback host through the host alias in a container.
`tests/unit/gateway/test_gateway_http.py` covers the listener on the scope
address with only the split admitted, the peer check, the interface lookup
and the reserved name and ports. The `local_services` case of
`test_launch_keeps_secrets_and_public_network_outside_agent` in
`tests/unit/remote/test_isolated_sandbox.py` covers the aliases, the
configuration, the privileged-port sysctl, a gateway recreated without its
aliases and the refused unlabelled gateway image, and
`test_reattaching_to_a_running_sandbox_serves_its_local_services` the relay
on reattachment. On 2026-10-26 the Docker gate
`test_local_service_reaches_the_host_loopback_by_name_only` in
`tests/live/test_sandbox_docker.py` passed with a gateway image built from
the worktree: from the Codex split container, a service on the test host's
`127.0.0.1` answered at its name, while another loopback port at that name,
`host.docker.internal` and the gateway's MCP bridge port were unreachable.
The existing gateway gate passed with it.

## Related

- [Approved local services amendment](../../raw/product/sandbox-local-services-amendment.md)
- [Project sandbox policies](project-sandbox-policies.md): the policy, its gateway and the MCP relay this mirrors.
- [Isolated harness runtimes](../capabilities/isolated-harness-runtimes.md)
