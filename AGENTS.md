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

## LLM wiki

The LLM wiki connects approved product intent to architecture, implementation,
and test evidence. Start with [the wiki home](llm-wiki/Home.md) or
[the wiki index](llm-wiki/wiki/index.md).

Before adding or changing requirements, implementation evidence, or related wiki
documentation, read and follow
[`llm-wiki/WIKI_AGENTS.md`](llm-wiki/WIKI_AGENTS.md), the authoritative wiki
maintenance contract.
