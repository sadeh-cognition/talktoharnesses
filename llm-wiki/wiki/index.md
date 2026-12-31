---
type: index
title: Wiki Index
status: maintained
audiences:
  - product
  - developer
tags:
  - type/index
last_verified: 2026-11-08
verified_against_commit: 02ae68c43ab0ae65745b953f794f966db7ba0a83
---

# Wiki Index

Use this catalog to route into the maintained knowledge graph. Obsidian users should normally begin at [TalkToHarnesses Knowledge Base](../Home.md). Wiki web viewers typically open this page first.

## Maps of Content

- [Product overview](maps/product-overview.md): capabilities, journeys, requirements, and status.
- [Developer overview](maps/developer-overview.md): architecture, interfaces, decisions, operations, and evidence.
- [Requirements by status](maps/requirements-by-status.md): plugin-free delivery view.
- [Architecture and integrations](maps/architecture-and-integrations.md): system structure and external boundaries.
- [Compatibility and adapters](maps/compatibility-and-adapters.md): split-owned floors, probes, and provider adapters, including Muse Code SDK alignment and its approval limitation after resume, and Antigravity's ACP split.
- [HTTP API map](maps/http-api.md): authenticated HTTP/SSE clusters.

## Capabilities

- [Unified harness adapters](capabilities/unified-harness-adapters.md)
- [Persistent conversations and turns](capabilities/persistent-conversations.md)
- [Approvals and structured questions](capabilities/approvals-and-questions.md), including Codex MCP tool confirmations.
- [Django HTTP and SSE surface](capabilities/django-http-sse.md)
- [Floor-and-probe compatibility](capabilities/floor-and-probe-compatibility.md)
- [Search, retention, and transcripts](capabilities/search-retention-transcripts.md)
- [Isolated harness runtimes](capabilities/isolated-harness-runtimes.md), including seeded RTK rules for Codex, Grok, Muse, and Antigravity.
- [Official HTTP client](capabilities/official-http-client.md), including async token providers for shared credentials.

## Requirements and journeys

- [Probe and configure harnesses](requirements/probe-and-configure-harnesses.md)
- [Create and manage conversations](requirements/create-and-manage-conversations.md)
- [Submit turns and stream events](requirements/submit-turns-and-stream-events.md)
- [Report harness token usage](requirements/report-harness-token-usage.md)
- [Resolve approvals and structured questions](requirements/resolve-approvals-and-structured-questions.md): answer delivery replays the original success or failure and rejects changed duplicates.
- [Steer, interrupt, and switch harness](requirements/steer-interrupt-and-switch-harness.md)
- [Queue and edit prompts](requirements/queue-and-edit-prompts.md)
- [Apply approval rules](requirements/apply-approval-rules.md)
- [Search conversations](requirements/search-conversations.md)
- [Retain and prune transcripts](requirements/retain-and-prune-transcripts.md)
- [Export and import transcripts](requirements/export-and-import-transcripts.md)
- [Fork conversations](requirements/fork-conversations.md), including the first turn after the fork request returns.
- [Authenticate with JWT](requirements/authenticate-with-jwt.md)
- [Sign in to providers](requirements/sign-in-to-providers.md): each kind's credential status, sign-in flows that run the kind's own CLI, managed logins and sign-out over the API; no sign-in has been completed with a real account.
- [Host Django ASGI with readiness](requirements/host-django-asgi-with-readiness.md)
- [Provision sandbox workspaces](requirements/provision-sandbox-workspaces.md)
- [Reclaim sandbox scopes](requirements/reclaim-sandbox-scopes.md)
- [Customize sandbox images](requirements/customize-sandbox-images.md): Dockerfile instructions in a project's sandbox policy, built on each harness image.
- [Reach local services from sandboxes](requirements/reach-local-services-from-sandboxes.md): named host TCP services a policy forwards into its sandboxes through the gateway.
- [Host Django and run a conversation](journeys/host-django-and-run-a-conversation.md)
- [Resolve a pending approval](journeys/resolve-a-pending-approval.md)
- [Search conversations and apply retention](journeys/search-conversations-and-apply-retention.md)

## Technical design

- [TalkToHarnesses overview](overview.md)
- [Target users](concepts/target-users.md)
- [System context](architecture/system-context.md)
- [Technology stack](architecture/technology-stack.md)
- [Layered architecture](architecture/layered-architecture.md)
- [Provider adapters](architecture/provider-adapters.md), including Codex native error handling and Git worktree permissions.
- [Runtime isolation architecture](architecture/runtime-isolation.md)
- [Persistence and event sequencing](architecture/persistence-and-event-sequencing.md)
- [Observability](architecture/observability.md)
- [HTTP and SSE API](interfaces/http-and-sse-api.md)
- [Python application facade](interfaces/python-application-facade.md)
- [Adapter protocol](interfaces/adapter-protocol.md)
- [Official HTTP client interface](interfaces/official-http-client.md)
- [Model call capture](interfaces/model-call-capture.md)
- [Conversation](domain/conversation.md)
- [Harness instance](domain/harness-instance.md)
- [Turn and command](domain/turn-and-command.md)
- [Interaction](domain/interaction.md)
- [Conversation event](domain/conversation-event.md)
- [Persistence decision](decisions/persistence.md)
- [Event sequencing decision](decisions/event-sequencing.md)
- [Runtime isolation decision](decisions/runtime-isolation.md)
- [Hosts without sandboxes decision](decisions/hosts-without-sandboxes.md): an operator may run harnesses as local processes, without Docker and on native Windows.
- [Split services decision](decisions/split-services.md): proxy and per-kind runtime ownership.
- [Split session reattach decision](decisions/split-session-reattach.md): a restarted proxy continues the turn on a split session that outlived it.
- [Strict compatibility decision](decisions/strict-compatibility.md)
- [JWT authentication decision](decisions/jwt-authentication.md)
- [Retention decision](decisions/retention.md)
- [Floor-and-probe compatibility decision](decisions/floor-and-probe-compatibility.md)
- [Sandbox toolchain hygiene decision](decisions/sandbox-toolchain-hygiene.md): repo-declared workspace dependencies, policy image instructions, and an agent-proof service runtime.
- [Development guidelines](operations/development-guidelines.md)
- [Testing guidelines](operations/testing-guidelines.md)
- [Deployment](operations/deployment.md)
- [Upgrading](operations/upgrading.md)
- [Releasing](operations/releasing.md)
- [Performance gates](operations/performance-gates.md)
- [Wiki maintenance](operations/wiki-maintenance.md)
- [Glossary](glossary.md)

## Analyses

- [Orchestration Interaction Test Harness](analyses/orchestration-interaction-test-harness.md)

## Related

- [TalkToHarnesses Knowledge Base](../Home.md)
- [Wiki log](log.md)

- [Project sandbox policies](requirements/project-sandbox-policies.md): egress, credential exchange, read-only readiness, credential mount reconciliation, tool command checks, and companion repositories: main checkouts mounted read-only, and linked worktrees writable with a Git directory derived as `<checkout>/.git`, never recorded or discovered.
