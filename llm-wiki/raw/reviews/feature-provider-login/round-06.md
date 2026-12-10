# Strict Review — Round 06

- **Date:** 2026-12-10
- **Branch:** `feature/provider-login`
- **Base:** `53bc6bf7b04421ee2977bd838170d3c21ef0fc15`
- **Reviewed HEAD:** `90b3da52a0954524549b915a14e9eef2e629afd7`
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** [Sign in to Providers](../../wiki/requirements/sign-in-to-providers.md) (ADR 0010; cross-repo review with `agentbahn`, `agentbahn-py`, `agentbahn-ts`)
- **User Decision:** `fix all, record and commit`

## Findings and Decisions

### 1. `LoginFlows.cancel()` races `LoginFlows._adopt()` outside `_managed_lock`, allowing a `"cancelled"` sign-in to persist credentials to disk
- **Location:** `src/talktoharnesses/remote/login_flows.py:L398-L403, L545-L563`
- **Summary:** `_adopt()` released `_managed_lock` before calling `self._finish(flow, "succeeded")`, and `cancel()` called `self._finish(flow, "cancelled")` without acquiring `_managed_lock`, allowing `cancel()` to return `"cancelled"` while `managed.adopt()` concurrently persisted the login file to disk.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Moved `self._finish(flow, "succeeded")` inside `self._managed_lock(flow.kind)` in `LoginFlows._adopt()`, guarded `self._finish(flow, "cancelled")` inside `self._managed_lock(kind)` in `LoginFlows.cancel()` (keeping `_close()` outside the lock), and added a regression test in `tests/unit/remote/test_login_flows.py` (`53df237`).

### 2. `credential_status._status()` hardcodes `source = file_source` (`"host_login"`) on `_read()` failure even when no auth file exists and the failure came from an API key
- **Location:** `src/talktoharnesses/remote/credential_status.py:L45-L65`
- **Summary:** The `except (OSError, ValueError):` handler always assigned `source = file_source` (`"host_login"`), misreporting `"host_login"` when `credentials.auth_file` is `None` and an unsupported API key variable fails `CredentialVault.snapshot()`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Set `source = file_source if credentials.auth_file else "api_key"` in `src/talktoharnesses/remote/credential_status.py` and added a regression test in `tests/unit/remote/test_credential_status.py` (`53df237`).
