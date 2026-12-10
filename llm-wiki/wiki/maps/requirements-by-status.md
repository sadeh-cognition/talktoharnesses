---
type: map
title: Requirements by Status
status: maintained
audiences:
  - product
  - developer
tags:
  - type/map
  - audience/product
  - audience/developer
last_verified: 2026-09-05
verified_against_commit: 92bdf81138628204f7b58df5f1f80545abdbbde3
---

# Requirements by Status

Plugin-free delivery view of the public contracts documented in this vault.

## Partially implemented

- [Resolve approvals and structured questions](../requirements/resolve-approvals-and-structured-questions.md):
  Muse Code 1.0.3-R2198.1 can fail native approval settlement with a durability-fence error.

- [Report harness token usage](../requirements/report-harness-token-usage.md):
  Cursor Agent does not currently expose token usage through ACP.

- [Sign in to providers](../requirements/sign-in-to-providers.md):
  the credential status, sign-in flows, managed logins and sign-out are built;
  no sign-in has been completed with a real account, and no live gate covers
  one.

## Implemented

- [Probe and configure harnesses](../requirements/probe-and-configure-harnesses.md)
- [Create and manage conversations](../requirements/create-and-manage-conversations.md)
- [Submit turns and stream events](../requirements/submit-turns-and-stream-events.md)
- [Steer, interrupt, and switch harness](../requirements/steer-interrupt-and-switch-harness.md)
- [Queue and edit prompts](../requirements/queue-and-edit-prompts.md)
- [Apply approval rules](../requirements/apply-approval-rules.md)
- [Search conversations](../requirements/search-conversations.md)
- [Retain and prune transcripts](../requirements/retain-and-prune-transcripts.md)
- [Export and import transcripts](../requirements/export-and-import-transcripts.md)
- [Fork conversations](../requirements/fork-conversations.md)
- [Authenticate with JWT](../requirements/authenticate-with-jwt.md)
- [Host Django ASGI with readiness](../requirements/host-django-asgi-with-readiness.md)
- [Provision sandbox workspaces](../requirements/provision-sandbox-workspaces.md)
- [Reclaim sandbox scopes](../requirements/reclaim-sandbox-scopes.md)
- [Customize sandbox images](../requirements/customize-sandbox-images.md)

## Historical decisions

- [Strict compatibility decision](../decisions/strict-compatibility.md) is superseded by [floor-and-probe compatibility](../decisions/floor-and-probe-compatibility.md).

## Related

- [Product overview](product-overview.md)
- [TalkToHarnesses overview](../overview.md)
