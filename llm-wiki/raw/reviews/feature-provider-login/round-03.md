# Strict Review — Round 03

- **Date:** 2026-12-10
- **Branch:** `feature/provider-login`
- **Base:** `53bc6bf7b04421ee2977bd838170d3c21ef0fc15`
- **Reviewed HEAD:** `d9ff1d1fc86cc2136e7a0532561b8810a1b5cf76`
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** [Sign in to Providers](../../wiki/requirements/sign-in-to-providers.md) (ADR 0010; cross-repo review with `agentbahn`, `agentbahn-py`, `agentbahn-ts`)
- **User Decision:** `fix all, record and commit`

## Findings and Decisions

### 1. `AgentSignInDialog` still lets `poll()` start while `answer()` is in flight and clobber `"checking"` back to `"waiting"` (`agentbahn`)
- **Location:** `agentbahn/frontend/src/components/settings/AgentSignInDialog.tsx:L273-L315`
- **Summary:** `useVisibleInterval(poll)` stays enabled while `answer()` is in flight, allowing a poll that captures the same `sequence.current` to overwrite `"checking"` back to `"waiting"` or wipe `signIn` on a poll error.
- **Decision:** `fix`
- **Rationale:** Selected for fix (in `agentbahn`)
- **Outcome:** Fixed in `agentbahn` commit `47696f3d`.

### 2. `LoginFlows.sign_out()` deletes the managed login after running an up-to-60s `logout` container
- **Location:** `src/talktoharnesses/remote/login_flows.py:L424-L440`, `src/talktoharnesses/remote/managed_logins.py:L57-L96`
- **Summary:** Reading then removing the managed login across the `logout()` await can delete a newly adopted login, spawn duplicate logout containers, and keep revoked credentials active during logout.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Replaced `ManagedLogins.read()`/`remove()` with atomic `ManagedLogins.take(kind)` (renaming the kind's directory into a private staging path and reading/deleting it before returning), called `managed.take(kind)` before running best-effort `logout()`, and added concurrency regression tests in `tests/unit/remote/test_managed_logins.py` and `tests/unit/remote/test_login_flows.py` (`0b2a87a`).

### 3. `LoginContainer.exit_status()` races Docker container state teardown after PTY EOF
- **Location:** `src/talktoharnesses/remote/login_containers.py:L141-L150`, `src/talktoharnesses/remote/login_flows.py:L528-L531, L550-L556`
- **Summary:** Calling `reload()` once right after PTY EOF can still observe `State.Running == True` and return `None`, causing `_ending()` to misclassify `unsupported_image` as `no_login`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Updated `LoginContainer.exit_status()` to fall back to `container.wait(timeout=5)["StatusCode"]` when `reload()` still reports `State.Running`, catching `(DockerException, OSError)` cleanly, and updated `tests/unit/remote/test_login_containers.py` (`0b2a87a`).

### 4. `LoginFlows._forget_old()` only runs on `begin()`, violating `keep_finished` on reads and retaining 512 KiB PTY buffers
- **Location:** `src/talktoharnesses/remote/login_flows.py:L130, L325, L349-L356, L396-L398, L686-L689`
- **Summary:** Because `_forget_old()` is only invoked inside `begin()`, `get()`, `list()`, and `output()` keep serving expired finished flows and retaining their 512 KiB PTY output buffers indefinitely.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Switched `LoginFlows` monotonic timestamps from `loop.time()` to `time.monotonic()`, called `self._forget_old(time.monotonic())` in `list()` and `_flow()` as well as `begin()`, and expanded `test_finished_flows_are_forgotten_after_a_while` in `tests/unit/remote/test_login_flows.py` (`0b2a87a`).
