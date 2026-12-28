# Workspace setup merge conflicts amendment

Approved: 2026-12-28

Amends the sandbox workspace provisioning requirements: a merge conflict in
the files setup depends on no longer blocks the session. It is the one
exception to "No warn-and-continue mode: a broken setup blocks the turn."

Motivation: a session started to resolve a merge conflict in `pyproject.toml`
failed with `workspace_setup_failed` (Agentbahn run 529), because
`.tth/setup.sh` ran first and `uv sync` could not parse the conflicted file.
The conflict kept out the harness meant to resolve it.

## Decisions

- While `.tth/setup.sh` or a stamped dependency manifest holds merge conflict
  markers, TTH does not run the script and opens the session without a
  prepared environment. The proxy logs a warning naming the files.
- No `workspace_setup_*` event is emitted, since nothing ran.
- The stamp is left as it was, so the next session after the resolution runs
  the script unless the files match the last successful run.
- Every other setup failure still fails the session and the turn.
