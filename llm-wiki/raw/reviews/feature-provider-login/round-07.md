# Strict Review — Round 07

- **Date:** 2026-12-10
- **Branch:** `feature/provider-login`
- **Base:** `53bc6bf7b04421ee2977bd838170d3c21ef0fc15`
- **Reviewed HEAD:** `68966707d46e0e101e1d56f034de78391f417b6a`
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** [Sign in to Providers](../../wiki/requirements/sign-in-to-providers.md) (ADR 0010; cross-repo review with `agentbahn`, `agentbahn-py`, `agentbahn-ts`)
- **User Decision:** `fix all, record and commit`

## Findings and Decisions

### 1. `useSignInFlow` races overlapping `startHarnessSignIn` calls in `<StrictMode>` and on restart-during-start, self-cancelling the live sign-in (`agentbahn`)
- **Location:** `agentbahn/frontend/src/components/settings/useSignInFlow.ts:L45-L49, L86-L153, L233-L239`
- **Summary:** Because `startHarnessSignIn` omits `signal` to preserve late-start cancellation, a second effect run (such as React `<StrictMode>` remount or restarting during an in-flight start) fires a second `POST /sign-ins` before the aborted attempt's start and late cancel finish, causing the remount to join and lose its own sign-in or surface a bogus `409`.
- **Decision:** `fix`
- **Rationale:** Selected for fix (in `agentbahn`)
- **Outcome:** Fixed in `agentbahn` commit `f2e314f8`.

### 2. `credential_status._status()` still misattributes an unsupported API key to `file_source` whenever an auth file also exists
- **Location:** `src/talktoharnesses/remote/credential_status.py:L56-L65`
- **Summary:** `source = file_source if credentials.auth_file else "api_key"` inverted API-key precedence when both an unsupported API key variable and an auth file were present, misreporting `"host_login"` even though `CredentialVault._snapshot()` failed on `api_keys` before reading `auth_file`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Validated `credentials.api_keys` in memory first via `_read_api_keys()` in `src/talktoharnesses/remote/credential_status.py` before calling `_read()` for `auth_file`, and expanded regression tests in `tests/unit/remote/test_credential_status.py` (`a2f0f24`).
