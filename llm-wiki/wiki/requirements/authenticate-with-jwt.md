---
type: requirement
title: Authenticate with JWT
status: implemented
audiences:
  - product
  - developer
tags:
  - type/requirement
  - capability/http
  - status/implemented
last_verified: 2026-10-11
verified_against_commit: e36de368e3104ceede16c456e14c97ca9daae60b
sources:
  - raw/engineering/adr-0005-jwt-authentication.md
  - raw/product/django-admin-client-token-issuance.md
---

# Authenticate with JWT

## Intent

JWT bearer authentication is the only domain-endpoint authentication scheme.
Trusted hosts can provision initial client tokens in-process or through the
standard Django admin. Cookies, CSRF login for domain endpoints, and
package-owned user management are out of scope.

## Current behavior

HS256 tokens use `TALKTOHARNESSES_JWT_SIGNING_KEY`, which must be at least 32
bytes and must not equal Django `SECRET_KEY`. Only a hashed `jti` is stored. One
active token per Django user. Default expiry is 30 days. Rotate and revoke
endpoints exist. Hosts with the standard Django admin installed can select an
active user and issue its token; the raw token is shown on a non-cacheable,
one-time result page. All bearer failures return the same generic 401. Health,
readiness, and OpenAPI docs remain unauthenticated.

For deployment scripts, the `talktoharnesses_issue_token` management command
creates the service user (`--username`, default `agentbahn`) with an unusable
password when it is missing and refuses an inactive one. It reuses the current
token, read from `--current-token-file`, else `TALKTOHARNESSES_API_TOKEN`, else
the `--output-file`, while that token authenticates for the user and expires no
sooner than `--min-valid-days` (default 7) from now. A current token that a
still-valid token replaced since (rotated through the API, or issued through
the admin) is not reissued, so the client holding the replacement keeps
working; the command warns and prints `"replaced": true` without a token.
Only the token the client reads counts for that (the `--output-file` one when
given, so a missing file always gets a token), and never while one of the
candidates still authenticates for the user: that current token, merely close
to expiry, is renewed. Otherwise, or with `--force`, it issues a new one. It prints
`{"username", "token", "expires_at", "reused"}`; with `--output-file` it writes
only the bare token there (mode 0600, atomic replace) and leaves `token` out of
the output. The repository host sets the lifetime from
`TALKTOHARNESSES_TOKEN_TTL_DAYS` (a positive whole number; blank keeps 30) and
refuses its fixed local-development keys when `TTH_DEBUG` is off.

## Gap

No gap remains against ADR 0005.

## Acceptance criteria

- Domain endpoints reject missing, expired, revoked, and malformed bearer tokens with identical 401 bodies.
- Issuance is in-process via `issue_token`.
- An authorized Django administrator can issue a token for an active Django user
  without exposing the token digest or adding a remote issuance endpoint.
- The admin issuance response shows the raw token once and prevents response
  caching.
- Rotate replaces the active token; revoke invalidates it.
- Owner id is derived only from the authenticated user.

## Implementation evidence

- `src/talktoharnesses/django/auth.py` (`authenticate_token_sync` returns the
  user and expiry; `replacement_expiry_sync` recognizes a replaced token)
- `src/talktoharnesses/django/management/commands/talktoharnesses_issue_token.py`
- `host/settings.py` (`TALKTOHARNESSES_TOKEN_TTL_DAYS`, `*_FILE` keys)
- `src/talktoharnesses/django/admin.py`
- `src/talktoharnesses/django/templates/admin/talktoharnesses/apitoken/issue_token.html`
- `src/talktoharnesses/django/api/auth.py`
- `src/talktoharnesses/django/api/routes.py`

## Test evidence

- `tests/unit/django/test_auth.py`
- `tests/unit/django/test_issue_token_command.py` (first issue, reuse,
  reissue near expiry, `--force`, output file mode and content, invalid or
  foreign current tokens, a token rotated elsewhere, a changed signing key)
- `tests/unit/test_host_settings.py`
- `tests/unit/django/test_admin.py`
- `tests/e2e/test_phase5_api_gate.py`
- `tests/test_docs_ops.py::test_readme_django_setup_snippet_executes`

The recorded commit is the inspected baseline; the command and settings are
uncommitted worktree changes on top of it.

## Related

- [JWT authentication decision](../decisions/jwt-authentication.md)
- [Django HTTP and SSE surface](../capabilities/django-http-sse.md)
- [Host Django ASGI with readiness](host-django-asgi-with-readiness.md)
