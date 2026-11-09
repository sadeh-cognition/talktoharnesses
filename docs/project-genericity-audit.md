# Project-genericity audit: TTH and Agentbahn

> **Priority: important to fix.** Status: open, nothing fixed yet.
> Audited 2026-11-09 against TTH master `0c0e840`. The line references come
> from a read-only audit and should be confirmed before each fix.

## Context

TTH and Agentbahn should know nothing about the project a harness works on.
Project toolchains belong in the Project's sandbox policy
(`SandboxPolicy.image_dockerfile`, `egress`, `command_rules` in
`tth-types/src/tth_types/sandbox.py:164-191`, edited in Agentbahn's
`frontend/src/components/ProjectSandboxSettings.tsx`) or in the repo's own
`.tth/setup.sh`. This is the inventory of places that break that rule. Nothing
has been changed.

Your example is already fixed: no harness image installs pytest, ruff, mypy or
Playwright any more. What remains of the same mistake is the shared
Node/corepack/uv toolchain and the runtime code built around it.

Paths under "TTH" are relative to `/home/mokt/dev/talktoharnesses`, under
"Agentbahn" to `/home/mokt/dev/agentbahn`. All `tth-*/Dockerfile` files are
generated from `scripts/render_dockerfiles.py`, so image fixes go there.

## TTH findings

### Images (`scripts/render_dockerfiles.py`)

| # | Where | Mistake | Confidence |
|---|---|---|---|
| T1 | 279-283, 309-311 | Node 22 + `corepack enable` in every image "regardless of what the harness itself needs". Only opencode and prime-agent need Node (grok, cursor unclear); nothing needs corepack. | high |
| T2 | 341-345 | `uv` copied to `/bin/uv` "for agents working in mounted projects". TTH needs it only at build time. | medium |
| T3 | 215-216 | Cursor image adds `libatomic1` (for Pyright) and `make`. `ripgrep` may be a real Cursor need. | high / ambiguous |
| T4 | 334-340 | System git identity `Agentbahn Sandbox Agent`. | high |
| T5 | 26-38, `remote/sandbox_rtk.py:81-104`, `tth-claude/.../rtk_hook.py:36-74` | RTK baked in and seeded into each harness's global rules, with no off switch. Not project-specific, but an opinion no harness needs. | ambiguous |

### Runtime

| # | Where | Mistake | Confidence |
|---|---|---|---|
| T6 | `remote/sandbox_workspace.py:42-58`, `remote/sandbox.py:91-94` | `TOOLCHAIN_ENV` fixes uv/npm/corepack/pnpm/yarn cache variables and blocks operator overrides. | high |
| T7 | `remote/isolated_sandbox.py:502-507` | `npm_config_proxy`, `npm_config_cafile`, `UV_NATIVE_TLS` injected for every session. | medium |
| T8 | `remote/workspace_runner.py:57-78, 98-105` | Hardcoded manifest list (`pyproject.toml`, `package.json`, ...) and only `UV_`/`npm_`/`COREPACK_`/`PNPM_`/`YARN_` variables reach `.tth/setup.sh`. | medium |
| T9 | `tth-codex/src/tth_codex/harness/permissions.py:13-24` | Codex sandbox grants write access to the uv/npm cache dirs by name. | high |
| T10 | `remote/custom_images.py:70-73` | Project image instructions may not set `UV_*` or `PYTHON*`, so a Python project cannot configure itself through the intended seam. | medium |
| T11 | `tth-types/src/tth_types/sandbox.py:169-173` | Default egress allows pypi.org, files.pythonhosted.org, registry.npmjs.org. | high |
| T12 | `gateway/routes.py:301-304` | `git-receive-pack` always denied, assuming Agentbahn's host-side publication. | ambiguous |
| T13 | `command_policy.py:21-32, 95-96` | Fixed denylist (`npm publish`, `uv publish`, `twine upload`, `gh pr create`) with the message "must run through Agentbahn's host publication step". Belongs in per-policy `command_rules`. | high (message) / medium (list) |

### Agentbahn coupling in TTH

| # | Where | Mistake | Confidence |
|---|---|---|---|
| T14 | `host/settings.py:13-26`, `deploy/run-proxy.sh:14-15,57-66` | Reads `AGENTBAHN_ENV_FILE` and `~/.config/agentbahn/env`. | medium |
| T15 | `django/management/commands/talktoharnesses_issue_token.py:40`, `deploy/proxy-entrypoint.sh:23` | Default token user `agentbahn`. | medium |
| T16 | `remote/mount_plan.py:76-84` | Run-directory matching `<root>-*` mirrors Agentbahn's workspace layout. | ambiguous |
| T17 | `remote/sandbox.py:187` | Default mount root `$HOME/dev`. | low |

### TTH docs that mandate the non-generic behaviour

These would have to change with the code (wiki contract: `llm-wiki/WIKI_AGENTS.md`):
`llm-wiki/raw/product/sandbox-workspace-provisioning.md:7-11,35-37,43-44,62`,
`llm-wiki/wiki/decisions/sandbox-toolchain-hygiene.md:27`,
`llm-wiki/wiki/requirements/provision-sandbox-workspaces.md:25,33,56`,
`llm-wiki/wiki/requirements/project-sandbox-policies.md:37`,
`deploy/README.md:55-57,432-462`.
`llm-wiki/raw/product/sandbox-image-customization-amendment.md:22-23` already
says "Toolchains added to one project do not go into the shared images".

## Agentbahn findings

### High

| # | Where | Mistake |
|---|---|---|
| A1 | `workflows/built_in_steps/plan_feature/signatures.py:88-91,143-150`, `record.py:78`, `prepare.py:57-58` | Plan Feature requires `llm-wiki/WIKI_AGENTS.md` and fails if the plan is not recorded in the wiki. |
| A2 | `workflows/built_in_steps/wiki_sync/*`, `workflows/projects.py:170-172` | Wiki sync assumes the `llm-wiki/` directory name and this wiki's page/index/log layout. |
| A3 | `conf/defaults.py:433-435`, `workflows/wiki_lint.py:42-66`, `wiki_sync/synchronize.py:102` | Wiki lint is `uv run --project ../llmwiki llmwiki lint`: a sibling checkout, uv-specific, and its host path is put into the sandboxed agent's prompt. |
| A4 | `workflows/built_in_steps/browser_qa/*`, `built_in_workflows/browser_qa.py` | Browser QA tests Agentbahn's own web app (`scripts/qa/ensure_backend.sh`, `.qa-state/`, `frontend/node_modules/playwright`) but ships as a built-in for every Project. |
| A5 | `workflows/built_in_steps/failure_triage/inspect.py:33-35,54-56`, `workflows/code_version.py:45` | Failure triage tells the agent the Project checkout contains Agentbahn code at Agentbahn's own commit SHA. |

### Medium

| # | Where | Mistake |
|---|---|---|
| A6 | `implement_feature/prediction.py:24-27` | Prompt names `make restart`, Agentbahn's own target. |
| A7 | `code_review/instructions.py:3-6` | Review prompt names `db.sqlite3` / `huey.sqlite3`. |
| A8 | `built_in_workflows/review_new_python_definitions.py`, `semantic_python_linter.py:180-192` | Python-only built-in workflow (opt-in, clearly named; may be intended). |
| A9 | `workflows/context.py:436-440`, `codebase_agent_runner.py:97`, `agent_configurations/harness_lm.py:154,293` | With no Project, runs and the wiki fall back to Agentbahn's own checkout. |
| A10 | `local_review/safe_checks.py:51-58` | Per-Project safe checks run on the Agentbahn host, so the Project's toolchain must be installed there, not in its sandbox image. |
| A11 | `sandbox_policies/resolution.py:228-232`, `services.py:38`, `ProjectSandboxSettings.tsx:115` | Projects without settings inherit TTH's Python/npm egress default (T11). |
| A12 | `.tth/setup.sh:5,18,23` | Agentbahn's own setup relies on uv and Node from TTH's images instead of declaring them in its image instructions. This is what breaks first when T1/T2 are fixed. |

### Ambiguous

| # | Where | Note |
|---|---|---|
| A13 | `workspace_paths.py:7-16` | Workspaces default to `<project parent>/.agentbahn-workspaces`. |
| A14 | `local_review/instructions.py:23` | Only `REVIEW.md` / `AGENTS.md` are read; not configurable. |
| A15 | `feature_testing/data/feature_tree.json`, `services.py:47-51` | Feature testing is global and seeded with Agentbahn's own UI. |
| A16 | `workflows/worktrees.py:16` | Remote must be called `origin`. |
| A17 | `strict_code_review/rubric.py:18-20,56` | Fixed 1,000-line file limit in the rubric. |
| A18 | `sandbox_policies/schemas.py:19,69` | `main` / `master` always protected. |

## Gaps in the seam itself

- There is no per-Project field for test/lint/gate commands or for an
  instruction/wiki path, which is why A1-A3 and A6 are hardcoded.
- `image_dockerfile` only layers on TTH's image, has no build context, cannot
  set `UV_*`/`PYTHON*` (T10), and is skipped for sandboxes without a policy.

## Suggested order if you want these fixed

1. T1-T3, T6-T11, A11, A12 together: move Node/corepack/uv, their caches and
   registry egress out of TTH into Agentbahn's own Project policy and
   `.tth/setup.sh`; lift T10 first so that is possible. Update the TTH docs above.
2. T4, T13-T15: remove Agentbahn names from TTH (identity, messages, defaults).
3. A1-A5: make the wiki contract, wiki lint, Browser QA and failure triage
   per-Project or opt-in tooling rather than assumptions of built-in workflows.
4. Remaining medium items; decide the ambiguous ones case by case.

## Verification (once fixes are made)

- `python scripts/render_dockerfiles.py` then `deploy/build-splits.sh`; confirm
  `docker run tth-codex which node uv` finds nothing.
- TTH static gate (includes `scripts/check_split_drift.py`) and live gates
  (`tests/live/gate.py`).
- Run an Agentbahn Implement Feature run on Agentbahn itself with its new image
  instructions, and one on a non-Python repo with an empty policy.
