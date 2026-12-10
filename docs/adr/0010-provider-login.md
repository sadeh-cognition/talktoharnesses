# ADR 0010: Provider Login Through the API

- **Status:** Accepted
- **Date:** 2026-12-09

## Context

A harness kind gets its provider credential from the Docker host: an API key
variable, a login file named by `TTH_SANDBOX_<KIND>_AUTH_FILE`, or the native
login under `$HOME` that the operator made with the harness's own CLI
(`sandbox_auth.auth_file_from_env`). TalkToHarnesses never runs a login. The
phase plans rule it out for each adapter: `docs/phase4.md` (Grok: do not
"manage login/logout"), `docs/phase7.md` (Codex: "Do not call login/logout,
change accounts"; Claude Code: do not "manage login"; and, out of scope,
"Authentication setup, token/API-key storage, login/logout, browser/device
flows"), and `docs/implementation-plan.md` ("Do not expose SDK login/logout").
`deploy/README.md` tells operators to "Log in on the host; do not log in inside
agent containers."

`docs/deployment.md` and `docs/phase10.md` also say "Do not add login, OAuth,
or credential-storage flows". That sentence is about how API clients
authenticate to TalkToHarnesses ([ADR 0005](0005-jwt-authentication.md)) and
this decision leaves it as it is.

That keeps the package small, and it costs the people who use it:

- A new login needs a shell on the host. A containerized proxy mounts only the
  login directories found when it started, so a first login of a kind also
  needs `deploy/run-proxy.sh`, or the embedding application's installer, run
  again.
- On macOS the Claude login lives in the Keychain, where no container reads it.
- No endpoint reports which kinds have a credential. Clients learn it from a
  failed preparation or turn and can only tell the user to sign in on the host.

Client applications want their users to sign in from the application. The
reference is T3 Code, whose server runs each login as a small state machine and
streams it to the UI. A state carries at most one interaction of four kinds
(open a link, enter a device code, fill in fields, use a terminal), so the UI
needs no knowledge of any provider.

One rule must survive: a real provider secret never enters an agent sandbox.
The gateway's `CredentialVault` gives sandboxes handles and substitutes the
secret at the network edge.

## Decision

TalkToHarnesses runs provider logins on request. This supersedes the phase
plans' statements quoted under Context. It does not become an OAuth client of
any provider, and
credentials stay installation-wide: one per kind, shared by every API user.

1. **Status.** `GET /credentials` lists every kind with its state
   (`authenticated`, `unauthenticated`, `unknown`), the source in use (API key,
   configured file, host login, managed login), a display label where the login
   file holds one, and the login methods the kind offers. It reads what
   `HostCredentials` already resolves and starts no container.
2. **Login flows.** `POST /credentials/{kind}/logins` starts a flow. Its state
   (`starting`, `waiting`, `verifying`, `succeeded`, `failed`, `cancelled`) is
   read by polling and as server-sent events, and carries at most one
   interaction: `browser` (a link), `device_code` (a link and a code),
   `credentials` (named fields to fill in), or `terminal` (output to show and
   keystrokes to send back). `respond` answers an interaction and `cancel` ends
   the flow. One flow per kind runs at a time, and a flow expires.
3. **Login container.** A flow runs the harness CLI's own login command in a
   short-lived container of that kind's split image, so the CLI is the version
   the agent runs. The container has a pseudo-terminal, no project or workspace
   mount, no split service and no agent. It runs outside the policy gateway,
   which would replace the secrets the CLI has to receive.
4. **Each split package owns its login.** It names the command, and may add a
   parser that turns the command's output into a `browser`, `device_code` or
   `credentials` interaction. Without a parser, or when the parser does not
   recognise the output, the flow offers the raw `terminal`.
5. **Managed logins.** The CLI writes its native login file into a directory
   TalkToHarnesses owns, under its state directory, one per kind. A kind's
   login file resolves in this order: `TTH_SANDBOX_<KIND>_AUTH_FILE`, the
   managed login, the `$HOME` default. API key variables behave as today. The
   gateway reads and refreshes a managed login exactly as it does a host one.
6. **Sign-out.** `DELETE /credentials/{kind}` runs the CLI's logout command
   where it has one and removes the managed login. It never touches a login
   under `$HOME` or a configured file.
7. **Authorization.** Any authenticated user may read the status. Starting,
   answering and cancelling a flow, and signing out, need a Django permission.

API keys entered through the API are out of scope: they need a secret store the
package does not have.

## Evidence

Checked on 2026-12-09 against the local `:latest` split images. Each command
ran in a container with no mounts for 25 seconds and was then killed. No login
was completed.

| Kind | CLI in image | Command | What it asks for | Needs a terminal |
| --- | --- | --- | --- | --- |
| claude | 2.1.316, inside `claude_agent_sdk` | `claude auth login` | A link, then a pasted code | No |
| codex | 0.169.0, inside `codex_cli_bin` | `codex login --device-auth` | A link and a one-time code | No |
| cursor | 2026.10.22, `/opt/harness/cursor-agent` | `cursor-agent login` with `NO_OPEN_BROWSER=1` | A link; the CLI waits | No |
| grok | 1.0.98, `/opt/harness/grok` | `grok login --device-auth` | A link and a code | No |
| muse | 1.4.25, on `PATH` | `muse login` | A link and a code | No |
| antigravity | 1.5.14, `/opt/harness/antigravity` | `agy acp --login` | A link, then a pasted code or landing URL | No |
| opencode | 1.19.5, on `PATH` | `opencode auth login` | A provider and method picker | Yes |
| prime_agent | 0.10.2, on `PATH` | `prime-agent`, then `/login` | Its full-screen interface | Yes |

Further findings:

- Five kinds keep their CLI off `PATH`, which is why the split package, not the
  proxy, must name the command (decision 4).
- Plain `codex login` and `grok login --oauth` wait for a redirect to a
  loopback port inside the container. Neither is usable; the device-code forms
  are.
- `claude setup-token` prints nothing without a terminal. `claude auth login`
  does not need one.
- `opencode auth login -p <provider> -m <method>` skips both pickers, so a
  parser per provider is possible later.
- A command that reads the terminal must be the pseudo-terminal's foreground
  process group, or it is suspended before printing anything.

Not verified, because it takes a real account:

- that each CLI, run in the container, writes the file `AUTH_FILE_DEFAULTS`
  names, in the shape `CredentialVault` accepts;
- what Prime Agent's `/login` screen asks for;
- that a running sandbox of the kind picks up a login made after it started.

## Consequences

- Sign-in no longer needs a shell on the host, a proxy restart, or the macOS
  workaround. Host logins and API keys keep working unchanged.
- The login container is the one place outside the gateway where a real secret
  exists. It is kept away from project files and agents, and lives only as long
  as the flow.
- A split image must exist before its kind has a credential. Image building,
  which today follows the credential check, has to be reachable without one.
- New surface: a `tth-types` module for the status and flow models, routes and
  client methods, a login runner beside the sandbox code, and a login
  definition in each split package. Only new endpoints are added, so readers
  built against an earlier `tth-types` are unaffected.
- The phase plans are records of how each adapter was built and stay as
  written. `deploy/README.md` stays true: a login container is not an agent
  container. It gains the in-app sign-in once login flows exist.
- The wiki gains a requirement page for provider login.

## Implementation notes

The decision was built on 2026-12-09. Where the build refined the wording
above (what the status reports, a link on the `credentials` interaction, how
the image reads its CLI's output, how the login file leaves the container, and
what the permission covers) is recorded in
`llm-wiki/raw/engineering/provider-login-flows.md`, with what a run against
rebuilt images did and did not prove. A step's optional `note`, added on
2026-12-10 after the first sign-in tried with a real account, is recorded in
`llm-wiki/raw/engineering/provider-login-step-notes.md`.

## Open questions

- Whether the login container's network access is limited to the provider's
  sign-in hosts, and how, given that it cannot go through the policy gateway.
- Whether a managed login should win over a `$HOME` login, as proposed, when
  both exist.
- Whether the gateway should later capture the token exchange itself, as it
  does for Cursor's API-key exchange, so that no container ever holds a secret.
