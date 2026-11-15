# Codex network under a sandbox policy amendment

Approved: 2026-11-15

Amends the Codex workspace-write profile: under a Project sandbox policy, a
Codex session in workspace write has network access inside Codex's own
sandbox, and the policy's gateway decides what leaves the sandbox.

Motivation: Codex's workspace-write sandbox denies all network, even where a
policy sandbox already limits egress to its allowlist. In Agentbahn run 189
(2026-11-14) a yolo Implement Feature step could not download the Python
SDK generator from PyPI, which the agentbahn policy allows, and the Project's
HTTP client tests could not bind their local server (`EPERM`). The step
reported its work incomplete and the run failed. The user chose network
access for policy sessions only, keeping the reasons of the
[Codex yolo full access withdrawal](codex-yolo-full-access-withdrawal.md):
without a policy the sandbox has open network, so Codex keeps it denied.

## Decisions

- A Codex workspace-write session under a sandbox policy (one the proxy sends
  a workspace grant) turns network access on in its permissions profile.
- Its filesystem limits, approval policy and sandbox level are unchanged; this
  is not full access.
- A Codex session without a policy keeps Codex's network denial.
- Read-only and full-access sessions are unchanged.
