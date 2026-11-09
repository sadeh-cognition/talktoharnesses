# Codex yolo full access withdrawal

Approved: 2026-11-08

Withdraws the [Codex yolo full access amendment](codex-yolo-full-access-amendment.md)
before it was released. A yolo Codex harness without a mode runs with
workspace write, as before the amendment.

Motivation: a code review found that full access lifts Codex's inner sandbox
also where the container is not the boundary. A sandbox without a policy
binds the host's `~/dev` writable, has open network, and shares the Codex home
with harnesses that are not yolo. The run 84 failure (uv could not write its
cache on `/data`) is instead fixed in the workspace-write profile, which
grants the toolchain cache directories the sandbox manager points at `/data`.
