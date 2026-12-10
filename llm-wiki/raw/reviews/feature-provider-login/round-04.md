# Strict Review — Round 04

- **Date:** 2026-12-10
- **Branch:** `feature/provider-login`
- **Base:** `53bc6bf7b04421ee2977bd838170d3c21ef0fc15`
- **Reviewed HEAD:** `368d7638a60b7128291ab9376f23b52509356c11`
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** [Sign in to Providers](../../wiki/requirements/sign-in-to-providers.md) (ADR 0010; cross-repo review with `agentbahn`, `agentbahn-py`, `agentbahn-ts`)
- **User Decision:** `fix all, record and commit`

## Findings and Decisions

### 1. `AgentSignInDialog` stale error / hung-poll lifecycle bugs (`agentbahn`)
- **Location:** `agentbahn/frontend/src/components/settings/AgentSignInDialog.tsx:L205-L345, L388-L396`
- **Summary:** `show()` never cleared `error`, `polling.current` was an unscoped boolean without `AbortController`, and the 6-ref async block kept accumulating race bugs.
- **Decision:** `fix`
- **Rationale:** Selected for fix (in `agentbahn`)
- **Outcome:** Fixed in `agentbahn` commit `3ea455d2`.

### 2. `LoginContainer` / `DockerLoginContainers` only catch `DockerException`, letting `requests.RequestException` (`OSError`) and mid-stream `get_archive` errors kill prompt parsing or fail flows
- **Location:** `src/talktoharnesses/remote/login_containers.py:L111-L140, L165-L174, L225-L274`, `src/talktoharnesses/remote/login_flows.py:L475-L482`
- **Summary:** `requests.exceptions.RequestException` subclasses `OSError`, not `DockerException`, so transient Docker socket/timeout errors escaped `read_prompt()`, `login_file()` (including `_single_file(chunks)` outside `try`), `open()`, `logout()`, and `_remove()`, and an uncaught error in `_read_prompts()` could propagate out of `LoginFlows._run()`'s `finally:`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Caught `(DockerException, OSError)` uniformly across `login_containers.py` (including `_single_file(chunks, MAX_LOGIN_BYTES)` inside `login_file()`'s `try`) and `docker_ops.ensure_base_image()`, guarded `read_prompt()` and `prompts` teardown in `login_flows.py`, and added regression tests in `tests/unit/remote/test_login_containers.py` and `tests/unit/remote/test_login_flows.py` (`5be20a9`).

### 3. Round 03's `ManagedLogins.take()` renames the `kind` directory out from under concurrent `adopt()`, misclassifying a sign-out race as `unsupported_login`
- **Location:** `src/talktoharnesses/remote/managed_logins.py:L67-L101`, `src/talktoharnesses/remote/login_flows.py:L425-L440, L532-L547`
- **Summary:** `take()` renamed `self.root / kind.value` without coordinating with `_adopt()`, so a concurrent `sign_out()` could trigger `FileNotFoundError` inside `adopt()` and falsely mark the flow `unsupported_login`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Updated `ManagedLogins.take()` to atomically rename the login file itself and best-effort `rmdir()` empty kind directories, serialized `managed.adopt()` and `managed.take()` per kind in `LoginFlows` via `_managed_lock()`, and added a regression test in `tests/unit/remote/test_login_flows.py` (`5be20a9`).

### 4. `AgentAccountsSettings` misreports `"It keeps running on the account it uses now."` on non-`signed_in` sign-out (`agentbahn`)
- **Location:** `agentbahn/frontend/src/components/settings/AgentAccountsSettings.tsx:L109-L119`
- **Summary:** `stillRuns = account.source !== "app_login"` evaluated to `true` for `signed_out` (`source: null`) or `unusable` accounts with a leftover `has_app_login`.
- **Decision:** `fix`
- **Rationale:** Selected for fix (in `agentbahn`)
- **Outcome:** Fixed in `agentbahn` commit `3ea455d2`.
