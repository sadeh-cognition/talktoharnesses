# Strict Review — Round 05

- **Date:** 2026-12-10
- **Branch:** `feature/provider-login`
- **Base:** `53bc6bf7b04421ee2977bd838170d3c21ef0fc15`
- **Reviewed HEAD:** `1654ed98ed63fab5285e61d124b2cf15b9383127`
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** [Sign in to Providers](../../wiki/requirements/sign-in-to-providers.md) (ADR 0010; cross-repo review with `agentbahn`, `agentbahn-py`, `agentbahn-ts`)
- **User Decision:** `fix all, record and commit`

## Findings and Decisions

### 1. `useSignInFlow.show()` unconditionally clears `error` on every 1-second poll (`agentbahn`)
- **Location:** `agentbahn/frontend/src/components/settings/useSignInFlow.ts:L59-L67, L145-L168, L192-L201`
- **Summary:** After an `answer()` failure, the next 1-second poll receiving the unchanged `waiting` flow calls `show(next)` and wipes out `error` before the user can read it.
- **Decision:** `fix`
- **Rationale:** Selected for fix (in `agentbahn`)
- **Outcome:** Fixed in `agentbahn` commit `e8753039`.

### 2. Passing `signal: controller.signal` to `startHarnessSignIn` defeats late-start cleanup and leaks login containers (`agentbahn`)
- **Location:** `agentbahn/frontend/src/components/settings/useSignInFlow.ts:L98-L133`
- **Summary:** Aborting the side-effectful `POST /sign-ins` on unmount/restart discards the `201` response body containing `flow.id`, preventing the late-start `cancelHarnessSignIn` cleanup from running in real browsers.
- **Decision:** `fix`
- **Rationale:** Selected for fix (in `agentbahn`)
- **Outcome:** Fixed in `agentbahn` commit `e8753039`.

### 3. `DockerLoginContainers.logout()` can build a missing image, leaves container stdin open across `os.execv`, and waits up to 90s behind a 30s client timeout
- **Location:** `src/talktoharnesses/remote/login_containers.py:L48, L237-L274`, `src/talktoharnesses/remote/login_flows.py:L433-L450`, `src/talktoharnesses/client.py:L215`
- **Summary:** `logout()` triggered a full image build if the split image was absent locally, left fd 0 attached to the unclosed Docker attach socket across `os.execv`, and waited up to 90s (`_LOGOUT_SECONDS = 60`, `wait(timeout=90)`) inline on `DELETE /credentials/{kind}` behind the client's 30s default timeout.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Added `_existing_image()` in `src/talktoharnesses/remote/login_containers.py` so `logout()` skips without building on `ImageNotFound`, redirected fd 0 to `os.devnull` before `os.execv`, bounded `_LOGOUT_SECONDS = 15` with `wait(timeout=20)` inside the 30s client timeout, and added regression tests in `tests/unit/remote/test_login_containers.py` (`b5916cd`).

### 4. `_runtime()` defaults `not_found=_SIGN_IN_GONE` on routes that take no `sign_in_id` (`agentbahn`)
- **Location:** `agentbahn/agentbahn/harness_accounts/services.py:L116-L136, L176-L188, L211-L218`
- **Summary:** `start_harness_sign_in`, `list_harness_sign_ins`, and `sign_out_harness_account` inherited `not_found=_SIGN_IN_GONE`, which could misclassify a `404` with `code="not_found"` on those routes as a missing sign-in (`404`) instead of an outdated runtime (`502`).
- **Decision:** `fix`
- **Rationale:** Selected for fix (in `agentbahn`)
- **Outcome:** Fixed in `agentbahn` commit `e8753039`.
