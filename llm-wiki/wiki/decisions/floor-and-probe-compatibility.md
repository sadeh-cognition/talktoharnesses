---
type: decision
title: Floor-and-Probe Compatibility Decision
status: implemented
audiences:
  - developer
tags:
  - type/decision
  - audience/developer
last_verified: 2026-12-26
verified_against_commit: 23056eb72ed09d6c1bce00f08738eb9559e57108
sources:
  - raw/engineering/adr-0007-floor-and-probe-compatibility.md
---

# Floor-and-Probe Compatibility Decision

Compatibility is a floor plus live probe, not a patch grid. Each harness packages one floor identity, platforms, and adapter-owned capability flags. Probe rejects identities older than the floor or on an unpublished platform. Newer identities are accepted, except for a harness whose pinned SDK brings its own runtime (Claude Code and Codex): there the floor is that exact pair, and any other is rejected.

Models, modes, and efforts come from the live CLI. Resume is claimed only when the live agent advertises session loading. `latest_verified` is advisory and never fails a probe. This supersedes [strict compatibility](strict-compatibility.md) exact allowlists.

## Related

- [ADR 0007 source](../../raw/engineering/adr-0007-floor-and-probe-compatibility.md)
- [Floor-and-probe compatibility](../capabilities/floor-and-probe-compatibility.md)
- [Strict compatibility decision](strict-compatibility.md)
- [Probe and configure harnesses](../requirements/probe-and-configure-harnesses.md)
