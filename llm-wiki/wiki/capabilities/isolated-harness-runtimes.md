---
type: capability
title: Isolated Harness Runtimes
status: implemented
audiences:
  - product
  - developer
tags:
  - type/capability
  - capability/runtime
  - status/implemented
last_verified: 2026-11-01
verified_against_commit: bcdb67dcd446d9a4a1ad91efcbe1497d36973381
---

# Isolated Harness Runtimes

Each active conversation owns one supervised SDK or process runtime. Request handlers never own its lifetime. Disconnecting the last client does not interrupt work.

## Product value

Turns outlive HTTP requests. Harness execution occurs in the kind's split service, which runs in a restricted proxy-managed Docker container with explicitly mounted workspace access.

## Project policy changes

Managed execution now binds to [project sandbox policies](../requirements/project-sandbox-policies.md).
Homes, caches, mounts, and networks are scoped by policy revision and provider.
Credential handles replace copied host secrets. Rebuild split and gateway images
before rollout. All seven installed provider versions pass the focused live
create/resume login gate. Forced refresh remains covered by deterministic tests.

## Current implementation

The proxy's `RuntimeManager` mirrors split sessions through `RemoteProcessHandle`; each split's `ProcessSupervisor` creates, watches, and reaps the native runtime. SQLite uses a single-supervisor proxy profile. PostgreSQL may coordinate multiple proxy workers through transactional claims, renewable leases, and notifications without transferring a live split session.

Split images for claude, codex, cursor, opencode, grok, muse, and antigravity carry RTK (`rtk`) for filtered shell output. Claude applies it as an in-process SDK `PreToolUse` hook (`tth_claude.harness.rtk_hook`); the proxy seeds every other integration into the kind's home volume with `rtk init` during sandbox preparation (`talktoharnesses.remote.sandbox_rtk`): the cursor hook, the opencode plugin, and RTK's Codex rules file for codex, grok, muse, and antigravity, which have no RTK hook and follow the rules from their system prompt (Codex reads `~/.codex/AGENTS.md`, Grok its global `~/.grok/AGENTS.md`, agy its global `~/.gemini/GEMINI.md`, Muse its own personal rules in `~/.config/muse/AGENTS.md`, which the muse split also links into the private config directory it gives a harness with MCP servers). For every kind whose rules file is not Codex's own (grok, muse and antigravity) the seeding takes rtk's reference, and rules inlined there by earlier seeding, back out of `~/.codex/AGENTS.md`, removing the file when nothing else is left, because Muse 1.3 still reads it as foreign rules. Seeding is idempotent across re-preparation and fails open; `tests/unit/remote/test_sandbox_and_registry.py` covers the seeded script, and `scripts/render_dockerfiles.py` owns the shared installation block. prime_agent's `ipython` shell tool is invisible to RTK's Pi extension, so that image remains unchanged.

Every image carries `uv`, Node 22, `npm` and `corepack` for agents working in mounted projects, with interpreter and package caches on the policy-scoped `/data` volume; the split service's own venv is root-owned, off `PATH` and never referenced by an exported `UV_*` variable, and the harness child inherits neither the split token nor the split's Django settings module. Before a session starts or resumes in a working directory, the proxy runs that directory's repo-declared `.tth/setup.sh` inside the sandbox (stamped, locked, timed out, and reported through `workspace_setup_started` / `workspace_setup_completed`); a failing setup fails the turn with `workspace_setup_failed`. See [Provision sandbox workspaces](../requirements/provision-sandbox-workspaces.md). That script covers workspace dependencies; system packages and compilers come from the project policy's image instructions, which the proxy builds into a derived image on each kind's harness image. See [Customize sandbox images](../requirements/customize-sandbox-images.md).

## Requirements

- [Host Django ASGI with readiness](../requirements/host-django-asgi-with-readiness.md)
- [Submit turns and stream events](../requirements/submit-turns-and-stream-events.md)
- [Provision sandbox workspaces](../requirements/provision-sandbox-workspaces.md)
- [Customize sandbox images](../requirements/customize-sandbox-images.md)
- [Reach local services from sandboxes](../requirements/reach-local-services-from-sandboxes.md): TCP services of the host a policy names, forwarded by the gateway; nothing else on the host is reachable.

## Related

- [Runtime isolation architecture](../architecture/runtime-isolation.md)
- [Runtime isolation decision](../decisions/runtime-isolation.md)
- [Sandbox toolchain hygiene decision](../decisions/sandbox-toolchain-hygiene.md)
- [System context](../architecture/system-context.md)
