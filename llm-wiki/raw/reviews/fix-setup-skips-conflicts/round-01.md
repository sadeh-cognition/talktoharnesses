# Strict Review — Round 01

- **Date:** 2026-12-28
- **Branch:** `fix/setup-skips-conflicts`
- **Base:** `4069bfd66101a244b19de1e6e5dd6b6129f83751`
- **Reviewed HEAD:** `b3f637b597bca4204777c796ba92266c16c3ce0d`
- **Harness / Model:** Claude Code / Claude Opus 5.6
- **Feature / Requirement:** [Provision sandbox workspaces](../../../wiki/requirements/provision-sandbox-workspaces.md)
- **User Decision:** "fix all, and I approve the exception as an amendment"

## Findings and Decisions

### 1. The change adds a mode the approved requirement excludes
- **Location:** `llm-wiki/raw/product/sandbox-workspace-provisioning.md` (Exclusions, criteria 2 and 4), `llm-wiki/wiki/log.md:L3518-L3530`
- **Summary:** The approved input rules out a warn-and-continue mode and allows a silent skip only for a missing script or a matching stamp. The branch added a third case without recording the contradiction or asking for approval.
- **Decision:** `fix`
- **Rationale:** Selected for fix; the user approved the exception as a product amendment.
- **Outcome:** Added `raw/product/workspace-setup-merge-conflicts-amendment.md` and updated the requirement's intent, behavior, gap and acceptance criteria and the log entry (`8bc2555`).

### 2. The cache-key file list is the wrong test for "setup would fail"
- **Location:** `src/talktoharnesses/remote/workspace_runner.py:L72-L92,L163-L170`
- **Summary:** Conflicts in `go.mod`, `Cargo.toml`, `Gemfile`, `Pipfile`, `setup.py`, `pnpm-workspace.yaml` or a deeper package still failed the session, and the docstring claimed that setup "could only fail" on a conflict.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Added the missing source manifests and `setup.cfg` to `MANIFEST_NAMES`, softened the claim, and documented that files outside the list, such as deeper packages' manifests, are not covered (`8bc2555`).

### 3. `skip` means two opposite things and the outcome loses the difference
- **Location:** `src/talktoharnesses/remote/workspace_runner.py:L546-L551`, `src/talktoharnesses/remote/sandbox_workspace.py:L360-L366,L411-L416`
- **Summary:** `skip` meant both a prepared and an unprepared environment, told apart by an optional key that the outcome dropped, with the warning as another key check in `feed_phases`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** The runner emits a `conflicted` phase, `WorkspaceSetupStatus` has `"conflicted"`, and `outcome()` logs the files; the check in `feed_phases` is gone (`8bc2555`).

### 4. The docs promise a rerun that does not always happen
- **Location:** `src/talktoharnesses/remote/workspace_runner.py:L30-L33`, `deploy/README.md:L592-L596`, `llm-wiki/wiki/requirements/provision-sandbox-workspaces.md:L37`
- **Summary:** The earlier stamp is kept, so files restored to their stamped content (`git merge --abort`) match it and setup is skipped, contrary to the text.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Corrected the wording in all three places and added `test_undoing_a_conflicted_merge_matches_the_earlier_stamp` (`8bc2555`).
