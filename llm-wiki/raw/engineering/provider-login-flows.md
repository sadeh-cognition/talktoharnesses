# Provider login flows: how ADR 0010 was built

- **Date:** 2026-12-09
- **Decision record:** [ADR 0010](adr-0010-provider-login.md)

This note records how the login flows of ADR 0010 were built, where the build
refined the ADR's wording, and what was and was not proved.

## What was built

- **Contract** (`tth_types.logins`): `LoginFlow` (states `starting`, `waiting`,
  `verifying`, `succeeded`, `failed`, `cancelled`), the four interactions,
  `StartLogin`, `LoginAnswer` and `LoginOutput`. `CredentialStatus` gained
  `can_sign_in` and `has_managed_login`.
- **Each split package's login module** (`tth_<kind>.login`, with the vendored
  `shared/login_cli.py`): `python -m tth_<kind>.login` replaces itself with the
  CLI's login command, `... logout` with its logout command (exit status 3 when
  the CLI has none), and `... parse <base64 text>` prints what the output so
  far asks of the user.
- **Login containers** (`remote/login_containers.py`): created from the kind's
  split image with a pseudo-terminal, no mounts, every capability dropped, the
  default network, and a `timeout` that ends them after 20 minutes even when
  the proxy is gone. A proxy removes its own leftover login containers when it
  starts and ends its flows when it stops.
- **Flows** (`remote/login_flows.py`): one running flow per kind, held in the
  proxy process's memory. The proxy removes escape sequences from the CLI's
  output and has the image read it (`docker exec` of the `parse` action) once
  the output has been quiet for 0.4 seconds.
- **Managed logins** (`remote/managed_logins.py`): the login file is copied out
  of the container through the Docker archive API, checked with
  `CredentialVault` the way a sandbox's gateway reads it, and only then moved
  into `<TTH_LOGIN_DIR>/<kind>/`. The directory is refused as part of a sandbox
  mount, like the rest of the proxy's state.
- **API**: `POST` and `GET /credentials/{kind}/logins`,
  `GET /credentials/{kind}/logins/{id}`, `.../respond`, `.../cancel`,
  `.../output`, `.../events` (server-sent events) and
  `DELETE /credentials/{kind}`, with client methods for each.
- **Permission**: `talktoharnesses.manage_provider_logins`, declared on the
  `ApiToken` model (migration `0014_provider_login_permission`).

## Refinements of the ADR

1. **Status.** The status does not carry a display label for the account or a
   list of login methods. It says whether a sign-in would become the kind's
   login (`can_sign_in`) and whether a managed login is kept
   (`has_managed_login`).
2. **A `credentials` interaction may carry a link.** Claude Code and
   Antigravity print a link and then ask for the code its page shows, so the
   interaction has an optional `url` beside its fields. After an answer the
   flow is `verifying` until the CLI asks again, a login appears or the flow
   ends.
3. **A client can ask for the terminal from the start** (`StartLogin.terminal`),
   which skips the image's reading of the output.
4. **The image may ask for keystrokes.** A reading can name keystrokes the
   proxy types once: Muse Code's "Press Enter to open it in your browser"
   (it starts watching for the approval only after Enter) and Prime Agent's
   `/login`.
5. **The terminal is the fallback after 20 seconds** in which the image read
   no interaction out of the output.
6. **The login file is copied out, not bind-mounted.** A CLI writes more than
   its login into its configuration directory, and a bind mount would need the
   container's user to match the proxy's.
7. **Sign-out** gives the CLI's logout command a copy of the managed login
   through the container's standard input, so the login is in no part of the
   container's configuration. A logout command that fails does not keep the
   managed login from being removed. Antigravity, OpenCode and Prime Agent
   have no logout command that runs unattended; their login file is only
   removed.
8. **The permission covers reading a flow** as well as starting, answering and
   cancelling it: a flow shows the code that decides whose account the
   installation uses. `GET /credentials` stays open to any authenticated user.
   `talktoharnesses_issue_token --allow-provider-logins` grants the
   permission; the proxy container's entrypoint passes it unless
   `TTH_PROVIDER_LOGINS=0`.
9. **A sign-in is refused** (`invalid_state`) where it would not become the
   kind's login: the host keeps no managed logins, or
   `TTH_SANDBOX_<KIND>_AUTH_FILE` fixes the kind's login file. A second
   sign-in of a kind that has one running is refused with `login_in_progress`.

## Evidence

Checked on 2026-12-09 with images built from the working tree under the tag
`login-trial` (`deploy/build-splits.sh login-trial codex claude muse
prime-agent`), through the real `LoginFlows` and `DockerLoginContainers`. Each
flow was cancelled at its first interaction; no sign-in was completed.

| Kind | CLI | Interaction reached |
| --- | --- | --- |
| codex | 0.169.0 | `device_code` with the link and a ten-character code |
| muse | 1.4.25 | `device_code`; after the typed Enter the CLI printed "Waiting for approval" |
| claude | 2.1.316 | `credentials` with the authorize link and a `code` field |
| prime_agent | 0.10.2 | `terminal`, with the interface drawn |

`codex logout` ran on a made-up login file given through standard input and
exited with status 0. After the run no login container was left.

The readers of Grok, Cursor and Antigravity were written from their output of
the same day (ADR 0010, Evidence) and are covered by unit tests only; their
images were not rebuilt for this check.

## Not verified

- That any CLI, in the container, writes the login file `AUTH_FILE_DEFAULTS`
  names in a form `CredentialVault` accepts. This takes a real account.
- What Prime Agent's `/login` screen asks for.
- That a running sandbox of a kind picks up a login made after it started.
- The proxy container itself: the image was not rebuilt, so the entrypoint's
  `TTH_LOGIN_DIR` and `--allow-provider-logins` changes have not run.
- No live gate covers a sign-in.

## Open

- A flow lives in one proxy process. A deployment with several proxy processes
  would need the flows elsewhere.
- The login container's network is not limited to the provider's sign-in
  hosts (ADR 0010, Open questions).
