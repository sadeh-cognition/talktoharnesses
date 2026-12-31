---
type: map
title: Product Overview
status: maintained
audiences:
  - product
tags:
  - type/map
  - audience/product
last_verified: 2026-11-08
verified_against_commit: 02ae68c43ab0ae65745b953f794f966db7ba0a83
---

# Product Overview

TalkToHarnesses (TTH) gives [library embedders, Django hosts, and remote HTTP clients](../concepts/target-users.md) one persistence-backed way to drive local coding-agent CLIs.

## Capabilities

- [Unified harness adapters](../capabilities/unified-harness-adapters.md) cover Grok, Cursor, Codex, Claude Code, OpenCode, Prime Agent, Muse Code, and Antigravity.
- [Persistent conversations and turns](../capabilities/persistent-conversations.md) keep canonical transcripts independent of native harness state.
- [Approvals and structured questions](../capabilities/approvals-and-questions.md) pause turns for human or rule-based answers.
- [Django HTTP and SSE surface](../capabilities/django-http-sse.md) exposes authenticated APIs and replayable streams.
- [Floor-and-probe compatibility](../capabilities/floor-and-probe-compatibility.md) accepts identities at or above the packaged floor.
- [Search, retention, and transcripts](../capabilities/search-retention-transcripts.md) cover ranked search, owner-scoped cleanup, and portable documents.
- [Isolated harness runtimes](../capabilities/isolated-harness-runtimes.md) keep one supervised process per active conversation.
- [Official HTTP client](../capabilities/official-http-client.md) is the supported remote consumer.

## Journeys

- [Host Django and run a conversation](../journeys/host-django-and-run-a-conversation.md)
- [Resolve a pending approval](../journeys/resolve-a-pending-approval.md)
- [Search conversations and apply retention](../journeys/search-conversations-and-apply-retention.md)

## Requirements

- [Probe and configure harnesses](../requirements/probe-and-configure-harnesses.md)
- [Create and manage conversations](../requirements/create-and-manage-conversations.md)
- [Submit turns and stream events](../requirements/submit-turns-and-stream-events.md)
- [Report harness token usage](../requirements/report-harness-token-usage.md)
- [Resolve approvals and structured questions](../requirements/resolve-approvals-and-structured-questions.md): identical answers replay their original delivery outcome; provider refusals remain failures.
- [Steer, interrupt, and switch harness](../requirements/steer-interrupt-and-switch-harness.md)
- [Queue and edit prompts](../requirements/queue-and-edit-prompts.md)
- [Apply approval rules](../requirements/apply-approval-rules.md)
- [Search conversations](../requirements/search-conversations.md)
- [Retain and prune transcripts](../requirements/retain-and-prune-transcripts.md)
- [Export and import transcripts](../requirements/export-and-import-transcripts.md)
- [Fork conversations](../requirements/fork-conversations.md) and continue the new conversation with its own session.
- [Authenticate with JWT](../requirements/authenticate-with-jwt.md)
- [Host Django ASGI with readiness](../requirements/host-django-asgi-with-readiness.md)

## Related

- [Requirements by status](requirements-by-status.md)
- [Developer overview](developer-overview.md)
- [TalkToHarnesses overview](../overview.md)
