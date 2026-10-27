# Sandbox isolation keys on harnesses

Approved: 2026-10-27

An integrating application must be able to keep some harnesses out of each
other's sandboxes. Harnesses with the same policy revision, kind and roots
share a sandbox container today, so an agent can read the other sessions'
process arguments and configuration there, including their MCP servers'
gateway URLs. Those URLs carry no credentials, but the relay adds the stored
headers to every request through them, so an agent that finds another
harness's URL can call that server with the other harness's credentials.
Agentbahn's chat actions are the first consumer: each chat's harness carries
a credential that acts as one person, and one person's chats must not share
a sandbox with another person's.

## Requirements

- `HarnessConfiguration` gains an optional `isolation_key`: an opaque string
  of up to 64 characters (`[A-Za-z0-9_.:-]`). Omitted, the harness behaves
  exactly as today.
- A key needs a sandbox policy: without one, every harness of a kind shares
  one sandbox, so a configuration with a key and no policy is refused.
- The key is part of the sandbox scope identity. Harnesses with different
  keys never share a sandbox container, gateway, state directory or MCP
  routes; harnesses with the same key and otherwise the same scope share one,
  as harnesses without a key do today.
- The key is fixed at harness creation, like the rest of the configuration.
  Probes, sessions, resumes, rotations and reattachment after a proxy restart
  of the harness all run in its keyed scope; a switch to another harness runs
  the session in that harness's scope.
- Reclaiming idle scopes treats keyed scopes like any other.

## Scope

This proposal does not isolate the sessions of one key from each other and
does not change sandboxes for harnesses without a key.

## Acceptance criteria

1. A harness without `isolation_key` behaves exactly as today, including its
   scope name.
2. Two harnesses that differ only in their keys run in different containers
   with different gateways, state directories and MCP routes; two with the
   same key run in the same one.
3. Resume, rotation and a proxy restart keep a harness in its keyed scope.
4. An invalid key, or a key without a sandbox policy, is refused with a
   validation error.
5. Unit tests cover scope identity with and without a key and reattachment;
   the Docker live gate checks two harnesses with different keys get
   different containers.
