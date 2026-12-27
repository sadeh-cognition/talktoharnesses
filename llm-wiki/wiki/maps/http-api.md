---
type: map
title: HTTP API Map
status: maintained
audiences:
  - developer
tags:
  - type/map
  - audience/developer
last_verified: 2026-11-19
verified_against_commit: 3ed2966
---

# HTTP API Map

The Django Ninja API is mounted at `/api/v1`. Health, readiness, and OpenAPI documentation are unauthenticated. All other routes require a JWT bearer token.

## Clusters

- Auth: rotate and revoke tokens.
- Provider credentials: `GET /credentials` lists every harness kind with whether it has a provider credential on the host, where it comes from, how to supply one, and whether a sign-in is possible; the same for every user. With the `manage_provider_logins` permission, `POST /credentials/{kind}/logins` starts a sign-in that runs the kind's own CLI; `GET /credentials/{kind}/logins` and `.../logins/{id}` read flows, `.../respond` answers one, `.../cancel` ends it, `.../output` and `.../events` (server-sent events) carry its state and terminal output, and `DELETE /credentials/{kind}` signs the kind out of a login made this way ([Sign in to providers](../requirements/sign-in-to-providers.md)).
- Harnesses: create, list, probe, capabilities, models, modes, delete, and their sandbox's status and preparation without waiting (`GET /harnesses/{id}/sandbox`, `POST /harnesses/{id}/sandbox/prepare`).
- Conversations: create, list, rename (`PUT /conversations/{id}/title`; a given title goes before the harness's own, `null` takes it away), archive, pin, snooze, soft-delete, transcript export/import, fork (`POST /conversations/{id}/fork` makes a new conversation that begins with a copy of the turns that have ended, or of those up to `through_turn_id`).
- Turns: submit, queue edit/cancel, steer, interrupt, switch, sandbox policy refresh (`POST /conversations/{id}/sandbox-policy/refresh` switches an idle conversation onto its policy's latest revision, 204 when it already runs it), runtime close (`POST /conversations/{id}/runtime/close` releases an idle harness process; the next turn resumes it; `?release_sandbox=true` also stops the unused sandbox scope, keeping volumes).
- Reads across conversations: `POST /turns/query` pages turns of the given
  conversations newest first (`created_at`, then id) with each turn's prompt
  (500 characters), tool-call count, usage and the conversation's title,
  harness kind and model, filtered by time, status, harness kind and prompt text;
  `GET /conversations/usage?ids=...` (at most 200) sums each conversation's
  turns, tokens and costs per currency, with the tokens of uncosted turns apart.
  Both are reads; ids not owned or deleted are left out.
- Model calls: `GET /conversations/{id}/turns/{turn_id}/model-calls` returns
  what the turn's harness sent its model on each call, read from the
  harness's own records when the turn ended, each section once with its
  length and the call of the conversation that sent it first;
  `.../model-calls/{index}/sections` returns one call's section texts
  ([Model call capture](../interfaces/model-call-capture.md)).
- Interactions: list pending, draft, resolve.
- Approval rules and interaction audits.
- Search and retention.
- SSE event stream with `Last-Event-ID` replay, including the `workspace_setup_started` / `workspace_setup_completed` events that bracket a sandbox's repo-declared setup; a failing setup ends the turn with `workspace_setup_failed` (409 on direct HTTP surfaces).

- [Project sandbox policies](../requirements/project-sandbox-policies.md): read-only background probes, reconciled credential mounts, and companion repositories whose main checkouts mount read-only and whose linked worktrees mount writable with a Git directory derived as `<checkout>/.git`, never recorded or discovered.

## Related

- [HTTP and SSE API](../interfaces/http-and-sse-api.md)
- [Django HTTP and SSE surface](../capabilities/django-http-sse.md)
- [Authenticate with JWT](../requirements/authenticate-with-jwt.md)
- [Sign in to providers](../requirements/sign-in-to-providers.md)
- [Host Django ASGI with readiness](../requirements/host-django-asgi-with-readiness.md)
- [Official HTTP client interface](../interfaces/official-http-client.md)
- [Model call capture](../interfaces/model-call-capture.md)
- The official client supports shared async token providers for HTTP and SSE.
- [Provision sandbox workspaces](../requirements/provision-sandbox-workspaces.md)
