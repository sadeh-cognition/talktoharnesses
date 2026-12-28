---
type: requirement
title: Provision Sandbox Workspaces
status: implemented
audiences:
  - product
  - developer
tags:
  - type/requirement
  - capability/runtime
  - status/implemented
last_verified: 2026-11-10
verified_against_commit: 949334a8992cb03f573c298cdfc0931475fa69d0
sources:
  - raw/product/sandbox-workspace-provisioning.md
  - raw/product/on-demand-sandbox-provisioning.md
  - raw/product/sandbox-image-customization-amendment.md
  - raw/product/workspace-root-provisioning-amendment.md
  - raw/product/workspace-setup-merge-conflicts-amendment.md
---

# Provision Sandbox Workspaces

## Intent

A repository declares how its environment is prepared, and TalkToHarnesses runs that preparation inside the kind's sandbox before a harness works there. Clients inject nothing; the split service's own runtime stays invisible to agents; Python and Node toolchains download on demand into persistent caches.

Since the [sandbox image customization amendment](../../raw/product/sandbox-image-customization-amendment.md) (2026-09-28), `.tth/setup.sh` covers workspace dependencies only, such as `uv sync` or `npm ci` in a mounted worktree. System packages and compilers come from the project policy's image instructions; see [Customize sandbox images](customize-sandbox-images.md).

Since the [workspace root provisioning amendment](../../raw/product/workspace-root-provisioning-amendment.md) (2026-11-07), a harness's workspace roots are prepared like its working directory, so a companion repository's worktree the harness also writes to has its environment too.

Since the [workspace setup merge conflicts amendment](../../raw/product/workspace-setup-merge-conflicts-amendment.md) (2026-12-28), a merge conflict in the script or a stamped manifest holds setup back instead of failing the session, so a harness can resolve it.

## Current behavior

Every split image is rendered from `scripts/render_dockerfiles.py` with a root-owned service venv at `/opt/tth/venv` that is off `PATH`, not writable by the service user, and referenced only by the `CMD`. The image exports no `UV_*` variable. Agents get plain `uv`, Node 22, `npm` and `corepack` in every kind. `SandboxManager` injects the toolchain cache variables (`UV_CACHE_DIR`, `UV_PYTHON_INSTALL_DIR`, `UV_LINK_MODE`, npm, corepack, pnpm and yarn cache locations under `/data`) into every container as managed environment: operator passthrough cannot override them and a container lacking them is recreated.

Each split moves `TTH_SPLIT_TOKEN` and `DJANGO_SETTINGS_MODULE` out of `os.environ` once Django is configured (`tth_<kind>.shared.private_env.seal`), so neither the supervised process nor an SDK-spawned CLI inherits them.

Before `RuntimeManager` opens any split session (a client start or resume, a recovery resume after a worker crash, or a candidate runtime for a harness switch) it calls the remote adapter's `prepare_workspace` hook through one shared method. The `SandboxManager` runs `/bin/bash -e .tth/setup.sh` from the working directory inside the kind's running container through `docker exec`, as the service user, with a whitelist environment (`PATH`, `HOME`, `LANG`, `TERM`, `USER=agent`, `TTH_WORKSPACE_SETUP=1`, `TTH_HARNESS_KIND` and the toolchain variables). The in-container runner (`talktoharnesses.remote.workspace_runner`, shipped as source on the exec command line; its Unix-only lock import is deferred so the proxy package imports on Windows hosts) takes a per-directory `flock` under `/data/tth/workspaces/<key>/` and then a `flock` on the working directory itself, which every kind's sandbox sees through the same bind mount (a filesystem that cannot lock a directory skips that second lock and reports `directory_lock: false` on the runner's `start`, `skip` or `conflicted` phase; normal locked phases omit the field; the proxy logs a warning `workspace setup in <container> for <directory> could not take the shared directory lock`), compares a stamp (script bytes, container image id, dependency manifests and lockfiles at the root and one level down) with the last successful run, streams the merged output back, on timeout (`TTH_WORKSPACE_SETUP_TIMEOUT`, default 900 s) sends SIGTERM to the process group and SIGKILLs whatever is still in it after the grace period whether or not the shell already exited, and writes the post-run stamp only on exit 0. The proxy keeps only a rolling 4 KiB tail of the output while it streams and logs it line by line; the full log is the runner's `setup.log` in the state directory. A missing script or a matching stamp runs nothing. While the script or one of the stamped manifests holds merge conflict markers (a line starting with `<<<<<<< ` or `>>>>>>> `, so a half-resolved conflict counts), the runner does not run the script either: it reports `conflicted` with the files in `conflicts`, the proxy logs a warning naming them, the outcome's status is `conflicted`, and the session starts without events, so a harness can resolve a conflict that would likely make setup fail. The stamp is left as it was, so the next session after the resolution runs the script unless the files are back to their stamped content, as after `git merge --abort`.

The working directory is set up first, then each workspace root (`HarnessConfiguration.workspace_roots`, deduplicated, in the configured order), each from its own root's `.tth/setup.sh` with its own lock, stamp and events. `runtime/workspace_setup.py` drives that order (`setup_directories`) and passes each directory to the adapter hook. The first failure fails the session, and the roots after it are not set up. A root that the policy's sandbox binds read-only, such as a read-only dependency, is skipped, since its setup could not write there. `SandboxManager.prepare_workspace` spells each directory as the sandbox mounts it before taking its lock and reading its stamp: links below the mount root that binds it are resolved, while the root keeps the path it is bound at, even when the root is itself a symbolic link (`~/dev` on another drive). A trailing slash, a link to the directory or its resolved path therefore share one lock and one stamp and are not set up twice, a directory outside every mount root (by its resolved path, or by its spelling when it does not exist) is refused with `sandbox_path_not_mounted`, and with `TTH_WORKSPACE_SETUP=0` no path is examined at all. A directory inside a mount root that does not exist (a worktree created later or removed, a dangling link) or has no `.tth/setup.sh` is reported `absent` from the proxy host without a `docker exec`, so the session starts as it did before roots were set up, and roots without a script cost nothing per session. The lock, stamp and run use the sandbox's spelling, while the `workspace_setup_*` events name each directory as the configuration spells it, so a client can match them to its roots. A directory configured under another spelling than the sandbox's gets a new stamp key, so its setup reruns once after this change. The skipping of read-only roots and the single setup per spelling are implementation choices that the amendment does not cover and that await approval. A root's script runs in the sandbox of the harness's policy, so the egress and image it needs come from that policy. Before 2026-11-07 only the working directory was set up, and a companion worktree had no environment in the sandbox.

For each run, the manager commits `workspace_setup_started` while the script runs and `workspace_setup_completed` (status `succeeded`, `failed` or `timed_out`, exit code, duration and a redacted 4 KiB output tail) before `session_started`, `session_resumed` or `session_failed`. One recorder per run (`runtime/workspace_setup.py`) owns those writes and commits them without a process row, so no setup event can change the process status; it retries optimistic conflicts so a concurrent client write cannot turn a setup failure into a retryable persistence error, and once the setup await is cancelled (shutdown) or has returned, a progress callback still arriving from the docker exec thread is dropped instead of reviving a failed process record. A failure raises `workspace_setup_failed` with a fixed-vocabulary reason (`exit_status`, `timeout`, `lock_timeout`, `runner_error`); the command processor settles the turn with `turn_failed` without retrying, and the HTTP layer maps the code to 409. `TTH_WORKSPACE_SETUP=0` disables the feature. Candidate runtimes for harness switches run setup without lifecycle events. A recovery resume runs setup like a client resume: a matching stamp runs nothing, and a setup failure rejects the native resume so the coordinator falls back.

## Gap

Only conflicts in the script and the stamped manifests (at the root and one level down) hold setup back; one in another file the script reads, such as a deeper package's manifest, still fails the session. Each kind keeps its own stamp, so every kind runs a directory's setup once; the directory lock only makes them take turns. The cross-kind directory lock is an implementation choice that awaits approval. Per-kind `/data` volumes duplicate toolchain caches across kinds. A cancelled setup await cannot stop the docker exec already running in the container; the script finishes on its own and only its reporting is suppressed.

## Acceptance criteria

- An agent's `uv`, `pip` or `npm` in a mounted project cannot alter the split service's runtime; `/v1/health` stays healthy across a session that installs project dependencies.
- A working directory with `.tth/setup.sh` is provisioned before the harness starts or resumes there, including recovery resumes and candidate runtimes; a matching stamp skips the script; a changed script, manifest or image runs it again.
- While the script or a stamped manifest holds merge conflict markers, the script does not run and the session opens; the next session after the resolution runs it unless the stamp matches.
- Each workspace root with `.tth/setup.sh` is provisioned the same way before the session opens, after the working directory.
- A non-zero exit or timeout fails the session and the turn with `workspace_setup_failed` and a reason, without retry, even when persisting the outcome hits an optimistic conflict.
- A timed-out script leaves no process from its group running, even when the shell exited on SIGTERM before its children.
- A setup progress event that arrives after the session was cancelled and failed is not recorded and does not change the process record.
- `workspace_setup_started` and `workspace_setup_completed` bracket a run; nothing is emitted for a missing script, a matching stamp or a script held back by merge conflict markers.
- Every split image carries `uv`, Node 22, `npm` and `corepack`; interpreter and package caches persist on `/data`.
- The harness process environment carries neither `TTH_SPLIT_TOKEN` nor `DJANGO_SETTINGS_MODULE`.
- Setup still runs in a sandbox whose image a rebuild has since replaced; the stamp uses the image id the container recorded.

## Implementation evidence

- `scripts/render_dockerfiles.py` (`SERVICE_VENV`, `_uv_sync`, Node and corepack in the common prefix)
- `src/talktoharnesses/remote/sandbox_workspace.py` (`TOOLCHAIN_ENV`, `run_setup`, `WorkspaceSetupFailed`)
- `src/talktoharnesses/remote/workspace_runner.py`
- `src/talktoharnesses/remote/sandbox.py` (`SandboxConfig.workspace_setup_*`, `SandboxManager.prepare_workspace`, `_environment`, `_container_matches`)
- `src/talktoharnesses/remote/adapter.py` (`WorkspaceSetupProvider`, `RemoteHarnessAdapter.prepare_workspace`)
- `src/talktoharnesses/runtime/workspace_setup.py` (`prepare_workspace`, `WorkspaceSetupRecorder`; called from the three session-opening paths in `runtime/manager.py`)
- `tth-types/src/tth_types/enums.py`, `tth-types/src/tth_types/errors.py`, `tth-types/src/tth_types/events.py` (`WORKSPACE_SETUP_FAILED`, `WorkspaceSetupStartedPayload`, `WorkspaceSetupCompletedPayload`)
- `tth-*/src/tth_*/shared/private_env.py`, `tth-*/src/tth_*/asgi.py`, `tth-*/src/tth_*/auth.py`
- `deploy/README.md` (Toolchains and caches, Workspace setup)

## Test evidence

- `tests/test_render_dockerfiles.py`
- `tests/unit/remote/test_workspace_runner.py` (`test_kinds_sharing_a_directory_take_turns`, `test_lock_timeout_when_another_kind_holds_the_directory`, `test_directory_that_cannot_be_locked_still_runs`, `test_conflict_markers_hold_the_script_back_until_they_are_resolved`, `test_a_half_resolved_conflict_holds_the_script_back`, `test_undoing_a_conflicted_merge_matches_the_earlier_stamp`)
- `tests/unit/remote/test_sandbox_workspace.py`
- `tests/unit/remote/test_sandbox_and_registry.py` (toolchain environment, `prepare_workspace`, path spellings, absent directories and scripts)
- `tests/unit/remote/test_isolated_sandbox.py` (`test_workspace_setup_runs_only_where_the_scope_binds_writable`)
- `tests/runtime/test_workspace_setup.py` (events, failure, conflict retry, cancellation, candidates, recovery, workspace roots)
- `tests/unit/remote/test_remote_adapter.py` (`test_prepare_workspace_sets_up_the_directory_it_is_given`)
- `tests/unit/application/test_command_processor.py` (`test_startup_error_settles_command_instead_of_retrying`)
- `tth-*/tests/test_private_env.py`
- `tests/live/test_sandbox_workspace_live.py` (`TALKTOHARNESSES_SANDBOX_WORKSPACE=1`)

## Related

- [Isolated harness runtimes](../capabilities/isolated-harness-runtimes.md)
- [Sandbox toolchain hygiene decision](../decisions/sandbox-toolchain-hygiene.md)
- [Customize sandbox images](customize-sandbox-images.md)
- [Split services decision](../decisions/split-services.md)
- [Probe and configure harnesses](probe-and-configure-harnesses.md)
- [Deployment](../operations/deployment.md)
- [Approved sandbox workspace provisioning](../../raw/product/sandbox-workspace-provisioning.md)
- [Workspace root provisioning amendment](../../raw/product/workspace-root-provisioning-amendment.md)
- [Workspace setup merge conflicts amendment](../../raw/product/workspace-setup-merge-conflicts-amendment.md)
