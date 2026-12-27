---
type: capability
title: Floor-and-Probe Compatibility
status: implemented
audiences:
  - product
  - developer
tags:
  - type/capability
  - capability/compatibility
  - status/implemented
last_verified: 2026-12-26
verified_against_commit: 23056eb72ed09d6c1bce00f08738eb9559e57108
---

# Floor-and-Probe Compatibility

Each harness packages one floor identity, published platforms, and adapter-owned capability flags. Probe rejects identities older than the floor or on an unpublished platform. Newer identities are accepted, except for a harness whose pinned SDK brings its own runtime (Claude Code and Codex): there the floor is that exact pair, and any other is rejected.

## Product value

Consumers get a hard contract without a patch grid. A new patch of an installed CLI above the floor does not require a compatibility JSON edit to run; an SDK bump moves the exact pair of Claude Code or Codex with it. `SUPPORTED_HARNESSES.md` is aggregated from compatibility data owned by each split project. `latest_verified` is advisory (`verified`, `behind_verified`, `ahead_of_verified`, `unknown`) and never fails a probe.

## Current implementation

Packaged JSON under each `tth-<kind>/src/tth_<kind>/data/compatibility/` directory stores floors and last-verified notes. The split computes the version advisory at probe and copies adapter-owned flags onto the live identity. Resume is claimed only when the live agent advertises session loading (or, on Antigravity, `sessionCapabilities.resume`). Missing split dependencies, malformed version output, protocol mismatch, and unsupported operations fail closed.

## Requirements

- [Probe and configure harnesses](../requirements/probe-and-configure-harnesses.md)

## Related

- [Floor-and-probe compatibility decision](../decisions/floor-and-probe-compatibility.md)
- [Strict compatibility decision](../decisions/strict-compatibility.md)
- [Compatibility and adapters](../maps/compatibility-and-adapters.md)
- [Provider adapters](../architecture/provider-adapters.md)
