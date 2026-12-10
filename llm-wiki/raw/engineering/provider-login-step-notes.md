# Provider login flows: a note on a step

- **Date:** 2026-12-10
- **Decision record:** [ADR 0010](adr-0010-provider-login.md)
- **Follows:** [Provider login flows](provider-login-flows.md)

This note records the first sign-in a person tried with a real account, what
stopped it, and the change made on their answer.

## What happened

A trial stack ran Agentbahn and TalkToHarnesses from the `feature/provider-login`
worktrees, apart from every other stack (its own env file, SQLite databases,
ports and `TTH_SCOPE_NAMESPACE`), on split images rebuilt from the worktree
under the tag `login-trial`. Its token came from Agentbahn's
`scripts/bootstrap_dev.py token`, which asked for the permission to manage
provider logins.

The user started a Codex sign-in on Agentbahn's accounts page. The flow
reached `device_code` (Codex CLI 0.169.0, `codex login --device-auth`). On
OpenAI's page the user saw, after signing in to their account:

> Enable device code sign-in for Codex, Excel, PowerPoint, and Word in ChatGPT
> Security Settings, then run "codex login --device-auth" again.

The page's Continue button was disabled. The CLI printed nothing about the
refusal: the flow stayed `waiting` on the same code until it expired. No login
was written.

OpenAI's Codex authentication documentation, read on 2026-12-10 through a
summary and not verbatim, names the same prerequisite: device code login has
to be enabled in the ChatGPT security settings of a personal account, or in
the workspace permissions by a workspace admin. It lists two fallbacks for a
machine without a browser: copying `~/.codex/auth.json` from a machine that
has one, and forwarding the CLI's callback port (`localhost:1455`) for the
ordinary `codex login`.

## The user's answer

Asked "Should I add the hint about OpenAI's device-code setting to the Codex
sign-in step?", the user answered "Yes, add the hint".

## What was built on that answer

- `tth_types.logins`: the `browser`, `device_code` and `credentials`
  interactions gained an optional `note` (1 to 500 characters): what the
  provider needs before the step can work, as a sentence a client shows beside
  the step. It speaks of the provider and its pages only, never of
  TalkToHarnesses, so a client can show it as it is. A `terminal` interaction
  has none: the CLI says what it needs on its own terminal.
- `tth_codex.login`: the reading of Codex's device-code prompt carries
  `DEVICE_CODE_NOTE`, which names the setting, where it is for a personal and
  for a workspace account, and that the sign-in has to be started again for a
  new code after turning it on.
- No other split sets a note. Nothing in the proxy changed: a reading's
  interaction already passes through `parse_login_interaction`.

## Choices the user has not reviewed

- The note is free text written in the split package, not a code a client
  translates. A client that words everything itself cannot reword it.
- The note is shown for every Codex device-code step, also to an account that
  has the setting on.
- Codex still signs in with a device code only. A second path that works
  without the setting (the ordinary `codex login`, with the address the
  browser ends on pasted back) was named to the user and not built.

## Evidence and what is not proved

- `tth-types/tests/test_logins.py` and `tth-codex/tests/test_login.py`.
- The Codex image was rebuilt under `login-trial` and the note was read on
  Agentbahn's page in the trial stack.
- Not proved: a completed sign-in with a real account. The wording about
  workspace accounts rests on the documentation summary above, not on a
  workspace account that was tried.
- Seen in passing: a login container shows as `unhealthy` in `docker ps`,
  because it inherits the split image's health check, which probes a split
  service the container does not run.
