---
type: requirement
title: Sign in to providers
status: partially-implemented
audiences:
  - product
  - developer
tags:
  - type/requirement
  - capability/http
  - status/partially-implemented
last_verified: 2026-12-29
verified_against_commit: 8b9167bffbfd3cf063bc5e43e365f13caf462b1f
sources:
  - raw/engineering/adr-0010-provider-login.md
  - raw/engineering/provider-login-flows.md
  - raw/engineering/provider-login-step-notes.md
---

# Sign in to providers

## Intent

A client application lets its users see which harness kinds have a provider
credential and sign in to a provider from the application, without a shell on
the TalkToHarnesses host. TalkToHarnesses runs each kind's own CLI login on
request and keeps the result as that kind's login. Credentials stay
installation-wide: one per kind, shared by every API user. TalkToHarnesses
does not become an OAuth client of any provider, and a real provider secret
still never enters an agent sandbox
([ADR 0010](../../raw/engineering/adr-0010-provider-login.md)).

## Current behavior

### Status

`GET /credentials` lists every harness kind, in `HarnessKind` order, with a
`CredentialStatus`:

- `state`: `authenticated` when the kind has a credential its sandboxes can
  use; `unauthenticated` when it has none, or a configured login file is gone;
  `unknown` when the resolved credential cannot be used, including an
  expired login, an unreadable file or an unsupported format.
- `source`: `api_key`, `configured_file` (`TTH_SANDBOX_<KIND>_AUTH_FILE`),
  `managed_login` (a login made through a sign-in) or `host_login` (the kind's
  login under `$HOME`). An expired login keeps its source when admission
  refuses it. An unreadable or unsupported login file is reported with its
  own source and blocks preparation even with a valid API key. See
  [Local expiry](#local-expiry) for when a key takes over.
- `reason` (`credential_missing`, `credential_expired`, `auth_file_missing`,
  `unsupported_login`) and `message`, for a kind that is not `authenticated`.
  The message gives the same guidance as a failed sandbox preparation.
- `required`: false for kinds that may start without a credential
  (`TTH_SANDBOX_CREDENTIAL_OPTIONAL`, OpenCode by default). A
  `credential_missing` result can also mean that a resolved file holds no
  login and blocks preparation. See [Local expiry](#local-expiry).
- `login_file` (relative to the home directory) and `api_key_variables`.
- `can_sign_in`: whether a sign-in would become the kind's login. False where
  the host keeps no managed logins, `TTH_SANDBOX_<KIND>_AUTH_FILE` fixes the
  kind's login file, or the host has an API key set for the kind.
- `has_managed_login`: whether a managed login is kept, in use or not.

A status never carries a secret or an absolute host path. Any authenticated
user may read it, and the answer is the same for every user. A service composed
without the sandbox layer answers with an empty list.

#### Local expiry

Status and sandbox preparation use the same host-side check. The check reads
the selected login file once and uses only local information. Preparation
checks before building images, then checks again before creating the sandbox
so that a login lost or expired during the build is caught. A cleared login with an ended marker is expired. A live refresh token
keeps a login usable even after its access deadline. With no refresh token,
access expires at the stored deadline or the JWT's expiry claim when no file
deadline is available. If refresh has already expired, access must have more
than five minutes left when its deadline is known. A multi-provider file is
expired only when every login in it has expired.

For kinds that can use a standalone API key, an admitted key is used over a
usable login and can take over when a resolved file lacks a login or its login
has ended or expired. Prime Agent reads its key from its login file. A
passthrough API key alone never admits Prime Agent, whether the file is absent
or contains a missing or expired login. When no key can take over from an
expired login, preparation fails with
`credential_expired` and status reports `unknown` with the login's source.
Unreadable files and unsupported formats block preparation even with a valid key.

`TTH_SANDBOX_CREDENTIAL_OPTIONAL` allows a kind to start without credentials
only when no login file resolves. A present file whose login is expired,
unsupported or missing still blocks preparation unless an admitted key can take
over under the rule above. For example, Claude Code may leave a file with only
MCP server logins after signing out. Renew or fix the login, remove the file, or
use an admitted key where supported. If removing a configured login file, clear
its `TTH_SANDBOX_<KIND>_AUTH_FILE` override too. A running gateway applies no
timestamp cutoff on its per-request credential read.

### Sign-in flows

`POST /credentials/{kind}/logins` starts a flow and answers at once with a
`LoginFlow` (`tth_types.logins`). Its `state` is `starting`, `waiting`,
`verifying`, `succeeded`, `failed` or `cancelled`. A `waiting` flow carries one
interaction:

- `browser`: a link; the CLI notices the sign-in by itself (Cursor).
- `device_code`: a link and a code (Codex, Grok, Muse Code).
- `credentials`: fields to send back, and optionally the link that hands them
  out (Claude Code and Antigravity ask for the code their page shows).
- `terminal`: the CLI's own terminal, with its size (OpenCode, Prime Agent, and
  any kind whose output was not understood within 20 seconds, or when the
  request asked for it with `terminal: true`).

A `browser`, `device_code` or `credentials` interaction can carry a `note`:
what the provider needs before the step can work, as a sentence for the
client to show beside the step. It names the provider and its pages only,
never TalkToHarnesses. Codex's device-code step carries one: OpenAI refuses
the code of an account whose device code sign-in is turned off, and the CLI
says nothing about it
([a note on a step](../../raw/engineering/provider-login-step-notes.md)).

`POST .../logins/{id}/respond` answers a `credentials` interaction with one
value per field, or a `terminal` one with keystrokes and a new size. After a
`credentials` answer the flow is `verifying`. `POST .../cancel` ends a flow.
`GET .../logins/{id}` reads it, `GET .../output?after=N` reads the terminal
output as base64 pages by byte offset, and `GET .../events` streams both as
server-sent events (`state`, `output`) until the flow has finished.
`GET /credentials/{kind}/logins` lists the kind's flows the proxy still knows.

One flow per kind runs at a time (`login_in_progress` otherwise), and a flow
that is not finished after 15 minutes fails as `expired`. A failed flow names
its `failure`: `start_failed`, `unsupported_image` (the image predates the
sign-in command), `no_login`, `unsupported_login`, `expired` or `interrupted`.
A sign-in is refused (`invalid_state`) where `can_sign_in` is false. Flows
live in the memory of the one proxy process and end with it.

### Login containers

A flow runs `python -m tth_<kind>.login` in a container made from the kind's
split image, so the CLI is the version the agent runs. The module, which each
split package owns, names the CLI's login and logout commands and reads what
the login command's output asks for; the proxy removes the terminal escape
sequences and has the image read the output as it arrives. A reading can also
name keystrokes the proxy types once (Enter for Muse Code, `/login` for Prime
Agent).

The container has a pseudo-terminal, no mount, no split service and no agent,
and every capability dropped. It uses Docker's default network, outside the
policy gateway, and is removed when its flow ends; a `timeout` inside it ends
it after 20 minutes regardless. A proxy removes its own leftover login
containers when it starts.

### Managed logins and sign-out

While the CLI runs and when it ends, the proxy copies the kind's native login
file out of the container. Only a file a sandbox's gateway can use is kept: it
is moved into `<TTH_LOGIN_DIR>/<kind>/` (mode 0600, directory 0700) and the
flow has `succeeded`. `TTH_LOGIN_DIR` defaults to `logins` beside
`TTH_SANDBOX_STATE_DIR`. A kind's login file resolves as
`TTH_SANDBOX_<KIND>_AUTH_FILE`, then the managed login, then the `$HOME`
default, on every use, so a sign-in needs no restart. The directory cannot be
part of a sandbox mount.

`DELETE /credentials/{kind}` runs the CLI's logout command on a copy of the
managed login, where the CLI has one that runs unattended (Claude Code, Codex,
Cursor, Grok, Muse Code), and removes the managed login whatever the command
did. It never touches a login under `$HOME` or a configured file.

### Authorization

Every sign-in route, reading a flow included, needs the Django permission
`talktoharnesses.manage_provider_logins` on the API user (`permission_denied`,
403, without it): a flow shows the code that decides whose account the
installation uses. `talktoharnesses_issue_token --allow-provider-logins` grants
it, and the proxy container does so for its token user unless
`TTH_PROVIDER_LOGINS=0`.

The official client has `list_credentials`, `start_login`, `list_logins`,
`get_login`, `answer_login`, `cancel_login`, `get_login_output`,
`stream_login` and `sign_out`.

## Gap

- No sign-in has been completed with a real account. The one tried, with
  Codex on 2026-12-10, stopped at OpenAI's page, which refused the code
  because the account's device code sign-in was off; the flow cannot notice
  that and waits until it expires. Not proved: that each
  CLI, in the container, writes the login file TalkToHarnesses expects in a
  form the gateway accepts; what Prime Agent's `/login` screen asks for; and
  that a running sandbox picks up a login made after it started.
- The readers of Grok's, Cursor's and Antigravity's output are unit-tested
  against output captured on 2026-12-09 and were not run in a rebuilt image.
- No live gate covers a sign-in, and the proxy container's entrypoint changes
  have not run in a rebuilt proxy image.
- The status carries no display label for the signed-in account.
- The login container's network is not limited to the provider's sign-in
  hosts.
- Codex signs in with a device code only, which an account has to allow
  first. A login container shows as `unhealthy` in `docker ps`: it inherits
  the split image's health check.
- API keys cannot be entered through the API (out of scope in ADR 0010).

## Acceptance criteria

- `GET /credentials` reports every kind's state and source, and whether a
  sign-in is possible, without starting a container.
- A login flow can be started, followed, answered and cancelled through the
  API, with at most one interaction at a time of the kinds `browser`,
  `device_code`, `credentials` and `terminal`.
- A flow runs the harness CLI's own login in a short-lived container of the
  kind's split image, with no project mount and no agent, outside the policy
  gateway.
- A kind without an output reader, or whose output the reader does not
  recognise, offers the raw terminal.
- A login made this way is used by the kind's sandboxes after
  `TTH_SANDBOX_<KIND>_AUTH_FILE` and before the `$HOME` default, and the
  gateway refreshes it like a host login.
- Sign-out removes only a managed login.
- One flow per kind runs at a time, and a flow expires.
- Reading the status needs any authenticated user; every sign-in route needs a
  Django permission.

## Implementation evidence

- `tth-types/src/tth_types/credentials.py` (`CredentialStatus`),
  `tth-types/src/tth_types/logins.py`
- `tth-<kind>/src/tth_<kind>/login.py` and `shared/login_cli.py` in every
  split package
- `src/talktoharnesses/remote/credential_status.py` (`credential_statuses`)
- `src/talktoharnesses/remote/sandbox_auth.py` (`HostCredentials.admit`)
- `src/talktoharnesses/gateway/credentials.py` (`CredentialVault.admit`, `snapshot`)
- `src/talktoharnesses/gateway/credential_expiry.py` (`LoginExpiry`)
- `src/talktoharnesses/remote/managed_logins.py` (`ManagedLogins`)
- `src/talktoharnesses/remote/login_containers.py` (`DockerLoginContainers`)
- `src/talktoharnesses/remote/login_flows.py` (`LoginFlows`)
- `src/talktoharnesses/remote/sandbox.py` (`SandboxConfig.auth_file`,
  `login_file_configured`, `managed_logins`)
- `src/talktoharnesses/remote/scoped_sandboxes.py`
  (`ScopedSandboxManager.credentials`, `_private_paths`)
- `src/talktoharnesses/application/provider_logins.py`,
  `src/talktoharnesses/application/service.py` (`list_credentials`,
  `provider_logins`)
- `src/talktoharnesses/django/api/routes.py`,
  `src/talktoharnesses/django/models.py` (the permission, migration
  `0014_provider_login_permission`)
- `src/talktoharnesses/django/management/commands/talktoharnesses_issue_token.py`
  (`--allow-provider-logins`), `deploy/proxy-entrypoint.sh`
- `src/talktoharnesses/django/asgi.py` (the composition starts and stops the
  flows)
- `src/talktoharnesses/client.py`

## Test evidence

- `tth-types/tests/test_credentials.py`, `tth-types/tests/test_logins.py`
- `tth-<kind>/tests/test_login.py` and `tth-<kind>/tests/test_login_cli.py`
  in every split package
- `tests/unit/remote/test_credential_status.py`
  (`test_status_and_sandbox_start_agree_on_login_admission`,
  `test_optional_kind_refuses_a_present_expired_login`,
  `test_optional_kind_refuses_a_file_without_its_own_login`,
  `test_prime_agent_credentials_come_from_its_login_file`,
  `test_standalone_api_key_is_admitted`)
- `tests/unit/remote/test_isolated_sandbox.py`
  (`test_prerequisites_fail_before_any_image_build_or_container`,
  `test_preparation_rechecks_login_after_building_the_image`)
- `tests/unit/gateway/test_credentials.py` covers local token deadlines and refresh writes.
- `tests/unit/gateway/test_gateway_http.py`
  (`test_running_gateway_admits_access_inside_the_refresh_window`)
- `tests/unit/remote/test_managed_logins.py`
- `tests/unit/remote/test_login_containers.py` (against a stand-in for the
  Docker daemon)
- `tests/unit/remote/test_login_flows.py` (the login command acted out by the
  test)
- `tests/unit/remote/test_scoped_sandboxes.py`
  (`test_credentials_follow_the_proxy_environment`)
- `tests/unit/application/test_service.py`
  (`test_credentials_are_read_through_the_sandbox_layer`)
- `tests/unit/django/test_provider_login_api.py` (`test_credentials_route`,
  `test_provider_sign_in_routes`)
- `tests/unit/django/test_issue_token_command.py`
- `tests/unit/test_client.py`
- A manual run on 2026-12-09 took real flows of Codex, Muse Code, Claude Code
  and Prime Agent to their first interaction in rebuilt images and cancelled
  them ([Provider login flows](../../raw/engineering/provider-login-flows.md)).
- A manual run on 2026-12-10, in a trial stack with Agentbahn in front, took
  a real Codex flow to its device code, where OpenAI's page refused the
  account; after the change the note was read on Agentbahn's page
  ([a note on a step](../../raw/engineering/provider-login-step-notes.md)).

The recorded commit is the inspected baseline; the feature is the change
committed on top of it.

## Related

- [HTTP API map](../maps/http-api.md)
- [Probe and configure harnesses](probe-and-configure-harnesses.md)
- [Project sandbox policies](project-sandbox-policies.md)
- [Authenticate with JWT](authenticate-with-jwt.md)
