# ADR 0011: Hosts Without Sandboxes

- **Status:** Accepted
- **Date:** 2026-12-25

## Context

Every harness runs in a Docker sandbox behind a credential gateway, and the
proxy refuses to start without the Docker CLI or on native Windows. On
2026-10-26 an unsandboxed host harness was rejected as a way to reach local
services.

The product owner now wants to run TalkToHarnesses, and Agentbahn on top of
it, on a machine without Docker, natively on Windows too, and does not need
the sandbox there (2026-12-25: "I want an option that does no sandboxing, so
it won't require Docker or MXC, and it should still work on Windows").
Microsoft's MXC sandbox was tried first and dropped for this option.

## Decision

An operator may turn sandboxes off for a whole host with
`TTH_SANDBOX_BACKEND=none`. Docker stays the default, and nothing changes for
hosts that use it. This supersedes the 2026-10-26 rejection for such hosts only.

1. **Local splits.** The proxy starts each kind's split on first use as an
   ordinary process of its own user, on a free loopback port with a random
   token, and drives it through the same split API as a container's
   (`LocalSplits` resolves endpoints for `RemoteHarnessAdapter`). It installs
   the split with `uv sync --frozen` into an environment of its own under
   `TTH_LOCAL_STATE_DIR`.
2. **They end with the proxy.** The proxy holds each split's standard input;
   end of file stops the split, however the proxy ended. On Windows a Job
   Object, elsewhere a process group, takes the harness processes along. So a
   proxy restart ends the turns in flight, unlike
   [ADR 0009](adr-0009-proxy-restart-keeps-turns.md), which still holds for
   Docker hosts. A starting proxy waits for the worker lease a killed one
   left, up to its duration.
3. **Policies are refused, not ignored.** Creating or using a harness that
   names a sandbox policy fails with `invalid_state`. A client that asked for
   protection must not run without it unawares. Isolation keys need a policy
   and are refused with it. `GET /harnesses/{id}/sandbox` reports
   `unsandboxed`.
4. **Logins are the user's own.** Each CLI reads the login and settings it
   keeps under the user's home, or its API key variable. API sign-ins need a
   login container and are not available. `tth-harness` reaches its model
   providers through the same relay as in a sandbox, here on a loopback port
   that asks for a secret of the running proxy, so its agent never holds a
   provider's key.
5. **The environment is an allow-list.** A split gets the user's ordinary
   session variables and its own kind's API keys, never the proxy's other
   variables, which hold its secrets. On Windows Git's bash comes first on its `PATH`,
   where `bash` would otherwise start WSL's.
6. **Workspace setup** runs `.tth/setup.sh` with the host's bash, Git's on
   Windows. The kinds share one environment, so they share one stamp per
   directory.

## Consequences

- Agents can read and change everything the proxy's user can, reach any
  network address, and use its credentials. Approval prompts still work;
  `yolo` harnesses run commands with nothing to hold them back. The proxy logs
  a warning at every start.
- The allow-list keeps secrets out of an agent's environment, not out of its
  reach: it can read the files they are kept in.
- No egress rules, read-only roots, command guard, image instructions, or
  process and memory limits.
- A kind works on Windows once its compatibility manifest lists `win32`,
  which needs a real turn there. Claude Code, Codex, OpenCode and `tth-harness`
  (against a stand-in provider) had one on 2026-12-25. The code and tests of
  the other kinds run there too, but they are still Linux only: Cursor Agent
  and Grok start there and wait for a login; Antigravity ran a turn, but its
  interrupt and approvals are not checked; Prime Agent publishes no Windows
  build; Muse was not tried.
- OpenCode allows commands and edits by itself. Its split makes it ask before
  both unless the harness is `yolo`, here and in a sandbox alike, also where
  the project's `opencode.json` allows them; what that file denies stays denied.
- Antigravity keeps its login in the Windows Credential Manager, so another
  home directory does not separate it from the user's account.
- npm's and other installers' Windows launchers are batch files, whose
  arguments `cmd.exe` reads again: `%NAME%` expands and quotes break. A split
  refuses to start one with such an argument (a model name, for example)
  rather than pass on something else.
