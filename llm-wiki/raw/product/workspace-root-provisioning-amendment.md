# Workspace root provisioning amendment

Approved: 2026-11-07

Amends the sandbox workspace provisioning requirements: TalkToHarnesses also
provisions a harness's workspace roots, not only its working directory.

Motivation: Agentbahn runs a workflow in one repository's worktree and gives
the harness worktrees of companion repositories as workspace roots, which it
also writes to. TTH ran `.tth/setup.sh` only in the working directory, so a
companion worktree had no environment in the sandbox. In Agentbahn run 70
(2026-11-07) the agent committed in an Agentbahn companion worktree, whose
pre-commit hook runs `uv run`; with no environment there and no way to build
one, the commit failed. Earlier runs had committed only by hand-building a
virtual environment in `/tmp`. The user asked for TTH to provision companion
worktrees.

## Decisions

- Before a session opens, TTH runs the repository-declared `.tth/setup.sh`
  of each workspace root the way it runs the working directory's: the same
  sandbox, contract, stamp, events and kill switch.
