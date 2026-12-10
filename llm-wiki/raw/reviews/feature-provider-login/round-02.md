# Strict Review — Round 02

- **Date:** 2026-12-10
- **Branch:** `feature/provider-login`
- **Base:** `53bc6bf7b04421ee2977bd838170d3c21ef0fc15`
- **Reviewed HEAD:** `8fcee20f887240a8fd954d31ed9378dc6e34e692`
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** [Sign in to Providers](../../wiki/requirements/sign-in-to-providers.md) (ADR 0010; cross-repo review with `agentbahn`, `agentbahn-py`, `agentbahn-ts`)
- **User Decision:** `fix all, record and commit`

## Findings and Decisions

### 1. `LoginFlows._read_prompts` deadlocks on `terminal_after` after answering a credentials step — unify on `_Flow.wait_change`
- **Location:** `src/talktoharnesses/remote/login_flows.py:L168-L189, L410-L417, L554-L578`
- **Summary:** While waiting on a `CredentialsInteraction`, `_read_prompts` sleeps indefinitely on `flow.unread`, and `begin_verifying()` only wakes `flow.waiters`, so a silent CLI hangs in `verifying` instead of falling back to the terminal after `terminal_after`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Removed `flow.unread`, added `_Flow.wait_change(timeout)` backed by `flow.waiters`, unified `events()` and `_read_prompts()` on `wait_change()` with `parsed_end` tracking and deadline checks, and added a regression test in `tests/unit/remote/test_login_flows.py` (`61235f1`).

### 2. `tth_prime_agent.login.read` drops `/login\r` permanently on initial ANSI-only output
- **Location:** `tth-prime-agent/src/tth_prime_agent/login.py:L26-L28`
- **Summary:** Returning `Reading(terminal=True, input=None)` for whitespace-only/empty stripped output exits `_read_prompts` forever before visible text arrives, so `/login\r` is never typed.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Returned `Reading()` until `text.strip()` is non-empty, then `Reading(terminal=True, input="/login\r")`, and updated `tth-prime-agent/tests/test_login.py` (`61235f1`).

### 3. `DockerLoginContainers.open()` destroys fast-exiting containers on `container.resize()`, masking `unsupported_image` as `start_failed`
- **Location:** `src/talktoharnesses/remote/login_containers.py:L208-L224`
- **Summary:** An `APIError` from `container.resize()` on a container that exited immediately after `start()` tears down the container and throws away its output, misclassifying `unsupported_image` or `no_login` as `start_failed`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Wrapped the initial `container.resize()` in `contextlib.suppress(DockerException)` and added a regression test in `tests/unit/remote/test_login_containers.py` (`61235f1`).

### 4. `AgentSignInDialog` poll/answer races, poll-error container leak, and unstable `onSignedIn` effect dependency (`agentbahn`)
- **Location:** `agentbahn/frontend/src/components/settings/AgentSignInDialog.tsx:L216-L290`
- **Summary:** Overlapping `poll()` calls could clobber `answer()`, `answer()` lacked staleness checks, poll errors cleared `latest.current` without cancelling the running sign-in, and the start effect depended on `onSignedIn` via `show`.
- **Decision:** `fix`
- **Rationale:** Selected for fix (in `agentbahn`)
- **Outcome:** Fixed in `agentbahn` commit `e7f645f4`.

### 5. `AnswerHarnessSignInRequest` drifts from `LoginAnswer`, causing HTTP 500 on >8 fields or >8192-char field values (`agentbahn`, SDKs)
- **Location:** `agentbahn/agentbahn/harness_accounts/schemas.py:L162-L180`, `agentbahn/agentbahn/harness_accounts/services.py:L142-L156`
- **Summary:** Missing `max_length=8` and 8192-character field-value limits let invalid payloads pass Ninja validation and crash with an unhandled `pydantic.ValidationError` (500) when constructing `LoginAnswer`.
- **Decision:** `fix`
- **Rationale:** Selected for fix (in `agentbahn`, `agentbahn-py`, `agentbahn-ts`)
- **Outcome:** Fixed in `agentbahn` commit `e7f645f4`, regenerated `agentbahn-py` (`f51f638`) and `agentbahn-ts` (`47d55d7`).

### 6. Duplicated managed-login eligibility rule across `credential_status.py` and `login_flows.py`
- **Location:** `src/talktoharnesses/remote/credential_status.py:L85`, `src/talktoharnesses/remote/login_flows.py:L673-L686`
- **Summary:** The rule deciding whether a managed login takes effect is written independently in `credential_status.py` and `LoginFlows._require_managed()`, risking drift.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Added `SandboxConfig.managed_logins_for(kind, environ)` in `src/talktoharnesses/remote/sandbox.py` and reused it from both `credential_status.py` and `LoginFlows._require_managed()` (`61235f1`).

### 7. `AgentSignInTerminal` misses the initial resize when the fitted viewport matches xterm's 80×24 default (`agentbahn`)
- **Location:** `agentbahn/frontend/src/components/settings/AgentSignInTerminal.tsx:L30, L99-L106`, `agentbahn/frontend/src/components/settings/AgentSignInDialog.tsx:L130`
- **Summary:** When `fit.fit()` computes xterm's default `80×24`, `onResize` never fires, leaving the container PTY at `120×40` and corrupting full-screen TUI output.
- **Decision:** `fix`
- **Rationale:** Selected for fix (in `agentbahn`)
- **Outcome:** Fixed in `agentbahn` commit `e7f645f4`.
