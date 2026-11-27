# Development instructions

## Feature worktrees

Make a feature branch's worktrees in its run workspace, where Agentbahn's
workflow runs (Strict Code Review, Implement Feature) work on it:

```bash
make -C ../agentbahn workspace BRANCH=feature/x PROJECT=$PWD
```

This puts a worktree of every writable repository of the Project side by side
in `~/dev/.agentbahn-workspaces/<branch>/<repository>` and prints the
Project repository's worktree to `cd` into. Do not create sibling worktrees
such as `git worktree add ../<repository>-<branch>`. A run moves a worktree it
finds outside its workspace into it and leaves a link at the old path. Remove
a finished branch's workspace as a whole with
`make -C ../agentbahn workspace-remove BRANCH=feature/x PROJECT=$PWD`, never one
worktree at a time.

## Required project guidance

Product requirements and engineering guidelines live in the
[`llm-wiki/`](llm-wiki/) knowledge base. Before changing an area of the project,
read and follow the relevant linked guidance:

- [Product overview](llm-wiki/wiki/maps/product-overview.md)
- [Development guidelines](llm-wiki/wiki/operations/development-guidelines.md)
- [Technology stack](llm-wiki/wiki/architecture/technology-stack.md)
- [HTTP API map](llm-wiki/wiki/maps/http-api.md)
- [Testing guidelines](llm-wiki/wiki/operations/testing-guidelines.md)

## Harness version bumps

A change that bumps a harness's SDK or CLI is done only once that kind's live
gate passes on an image built with the new version. Follow
[Harness version bumps](llm-wiki/wiki/operations/testing-guidelines.md#harness-version-bumps)
in the testing guidelines.

## Code review records

Record every code review round of this repository, and the decisions taken on
its findings, in `llm-wiki/raw/reviews/<branch-slug>/round-NN.md`:

- `<branch-slug>` is the reviewed branch lowercased, with `/` and every other
  non-alphanumeric character replaced by `-`, repeats collapsed and the ends
  trimmed (`feature/codex-pids` becomes `feature-codex-pids`). A detached HEAD
  or a path review uses the short commit SHA or a slug of the target.
- `NN` is two digits, one past the highest existing round of that branch,
  starting at `01`.
- Before reviewing, read the branch's earlier rounds: check that their `fix`
  items were resolved without regressions, and do not raise a finding again
  that was decided `skip` or `defer` unless the code changed in a way that
  undoes the earlier reason (cite the round when you do).
- Number the findings `1.`, `2.`, … so the user can answer by number. A review
  with no findings writes its round at once, with
  `- **Result:** Approved with no findings.` in place of the findings.
- Otherwise write the round as soon as the user decides, recording every
  finding: those not selected are `skip` with the rationale
  `Not selected in user response` unless the user gave another reason or
  deferred them. After the fixes, fill in each `fix` or `modified` finding's
  Outcome with what changed and the commit SHA, or `Fixed in working tree`.
- The rounds are tracked in Git on the reviewed branch and are not added to
  `llm-wiki/wiki/index.md` or any map.

```markdown
# Strict Review — Round NN

- **Date:** YYYY-MM-DD
- **Branch:** `<branch-name>`
- **Base:** `<base-branch-or-commit>`
- **Reviewed HEAD:** `<commit-sha>`
- **Harness / Model:** <harness and model>
- **Feature / Requirement:** <link to the requirement page, or the feature name>
- **User Decision:** <the user's answer, e.g. "fix all" or "fix 1, 3; skip 2">

## Findings and Decisions

### 1. <Short finding title>
- **Location:** `<path/to/file:L10-L45>`
- **Summary:** <one or two sentences on the problem>
- **Decision:** `fix` | `skip` | `defer` | `modified`
- **Rationale:** <the user's reason, "Selected for fix", or "Not selected in user response">
- **Outcome:** <what changed once fixed, or "Unchanged">
```

## LLM wiki

The LLM wiki connects approved product intent to architecture, implementation,
and test evidence. Start with [the wiki home](llm-wiki/Home.md) or
[the wiki index](llm-wiki/wiki/index.md).

Before adding or changing requirements, implementation evidence, or related wiki
documentation, read and follow
[`llm-wiki/WIKI_AGENTS.md`](llm-wiki/WIKI_AGENTS.md), the authoritative wiki
maintenance contract.
