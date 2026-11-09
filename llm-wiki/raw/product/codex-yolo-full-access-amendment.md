# Codex yolo full access amendment

Approved: 2026-11-08

Amends the harness configuration requirements: a yolo Codex harness without
a mode runs with Codex's full access sandbox level.

Motivation: Codex's default mode is workspace write, in which its own sandbox
lets commands write only to the working directory, the granted workspace
roots and their Git directories. A yolo session never asks for approval, so a
command that writes anywhere else fails instead of asking. In Agentbahn run 84
(2026-11-08) a yolo implementation step ran the project's pre-commit hook,
whose `uv run` could not lock uv's cache on the sandbox's `/data` volume
("Read-only file system"), and the step stopped. The user chose to have yolo
steps use full access; the sandbox container is the boundary.

## Decisions

- A yolo Codex harness whose mode is unset or `default` starts and resumes
  its threads with full access.
- A configured mode still decides: a yolo harness configured with
  `workspace_write` or `read_only` keeps that sandbox level.
- A harness that is not yolo keeps Codex's default, workspace write.
