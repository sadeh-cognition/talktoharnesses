# Strict Review — Round 01

- **Date:** 2026-12-10
- **Branch:** `feature/provider-login`
- **Base:** `53bc6bf7b04421ee2977bd838170d3c21ef0fc15`
- **Reviewed HEAD:** `b45508d5c746b1f361eb039b4a3261175532c2f8`
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** [Sign in to Providers](../../wiki/requirements/sign-in-to-providers.md) (ADR 0010; cross-repo review with `agentbahn`, `agentbahn-py`, `agentbahn-ts`)
- **User Decision:** `fix all, record and commit`

## Findings and Decisions

### 1. Unguarded state transitions and stale-parse race in `LoginFlows`
- **Location:** `src/talktoharnesses/remote/login_flows.py:L297-L302, L500-L548, L567-L585`
- **Summary:** `_Flow` fields are mutated across `await` boundaries without terminal-state or `read_from` epoch guards, allowing `_apply()` after `await self._type(...)` to resurrect finished flows (crashing `_snapshot()` with `ValidationError` on failed flows) and allowing stale `read_prompt` results to flip `verifying` back to `waiting`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Moved state transitions onto `_Flow` (`begin_verifying`, `offer_interaction`, `offer_terminal`, `resize_terminal`, `finish`, `fail`) with absorbing terminal states and `expected_read_from` epoch checks across `_read_prompts()` and `_apply()`, plus regression tests in `tests/unit/remote/test_login_flows.py` (`6d7c79c`).

### 2. `AgentSignInDialog` restart/unmount races and unserialized terminal input (`agentbahn`)
- **Location:** `agentbahn/frontend/src/components/settings/AgentSignInDialog.tsx:L217-L279`, `agentbahn/frontend/src/components/settings/AgentSignInTerminal.tsx:L74-L84`
- **Summary:** `restart()` raced `cancel` against `start`, unmounting during `start` leaked the container, and `AgentSignInTerminal.send()` fired overlapping unserialized keystroke requests.
- **Decision:** `fix`
- **Rationale:** Selected for fix (in `agentbahn`)
- **Outcome:** Fixed in `agentbahn` commit `dac693ed`.

### 3. `HarnessSignInStep` flattens discriminated union into nullable soup (`agentbahn`, SDKs)
- **Location:** `agentbahn/agentbahn/harness_accounts/schemas.py:L85-L105`
- **Summary:** Flattening the four step variants into nullable fields degraded both generated SDKs and the UI.
- **Decision:** `fix`
- **Rationale:** Selected for fix (in `agentbahn`, `agentbahn-py`, `agentbahn-ts`)
- **Outcome:** Fixed in `agentbahn` commit `dac693ed`, regenerated `agentbahn-py` (`a6784b8`) and `agentbahn-ts` (`9a9d77a`).

### 4. Repetitive error boilerplate, wrong 422 messages, and split client wrapper (`agentbahn`)
- **Location:** `agentbahn/agentbahn/harness_accounts/api.py:L41-L234`, `agentbahn/agentbahn/harness_accounts/services.py:L79-L158`, `agentbahn/agentbahn/talktoharnesses.py:L303-L307`
- **Summary:** Repeated `try/except` blocks across 8 endpoints bypassed Agentbahn's canonical exception bases, passed wrong 422 messages on non-answering routes, and split `list_credentials` into `talktoharnesses.py`.
- **Decision:** `fix`
- **Rationale:** Selected for fix (in `agentbahn`)
- **Outcome:** Fixed in `agentbahn` commit `dac693ed`.

### 5. Bespoke fetch/polling loops instead of canonical React hooks (`agentbahn`)
- **Location:** `agentbahn/frontend/src/components/settings/AgentAccountsSettings.tsx:L95-L123`, `agentbahn/frontend/src/components/settings/AgentSignInTerminal.tsx:L56-L108`
- **Summary:** Hand-rolled fetch/abort and polling intervals duplicated `useAbortableRequest` and `useVisibleInterval`.
- **Decision:** `fix`
- **Rationale:** Selected for fix (in `agentbahn`)
- **Outcome:** Fixed in `agentbahn` commit `dac693ed`.

### 6. Duplicated split-image provisioning and leaked socket in `DockerLoginContainers`
- **Location:** `src/talktoharnesses/remote/login_containers.py:L224-L258, L269-L290`, `src/talktoharnesses/remote/sandbox.py:L875-L902`
- **Summary:** `DockerLoginContainers._image()` duplicates `SandboxManager._ensure_image()`, `logout()` never closes its attached socket in `finally:`, and its inline script uses raw `os.write()` instead of `os.fdopen(..., "wb")`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Extracted `docker_ops.ensure_base_image` and called it from both `SandboxManager._ensure_image` and `DockerLoginContainers._image`; closed attached sockets in `open()` error handling and `logout()`'s `finally:` block, switched `logout()`'s staged write to `os.fdopen(descriptor, 'wb')`, and added socket-closure assertions in `tests/unit/remote/test_login_containers.py` (`6d7c79c`).

### 7. `can_sign_in` contract disagrees with API-key precedence
- **Location:** `src/talktoharnesses/remote/credential_status.py:L85`, `src/talktoharnesses/remote/login_flows.py:L627-L636`
- **Summary:** `can_sign_in` is documented as whether an API sign-in would become the kind's login, yet returns `True` when an API key overrides the login, forcing UI-side workarounds.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Updated `credential_status.py` (`can_sign_in = managed is not None and not configured and not credentials.api_keys`), `LoginFlows._require_managed()` to refuse sign-ins shadowed by an API key, `tth-types` docstrings, and unit tests (`6d7c79c`; UI simplified in `agentbahn` `dac693ed`).

### 8. `tests/unit/django/test_api.py` pushed past 1,000 lines + `talktoharnesses` hygiene regressions
- **Location:** `tests/unit/django/test_api.py:L820-L1076`, `deploy/proxy-entrypoint.sh`, `src/talktoharnesses/django/api/errors.py:L23-L39`
- **Summary:** New credentials/provider-login route tests pushed `test_api.py` from 877 to 1,076 lines; `deploy/proxy-entrypoint.sh` lost its `0755` mode; `ErrorCode.LOGIN_IN_PROGRESS` was omitted from `_CONFLICT_CODES`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Split credentials and provider-login API tests into `tests/unit/django/test_provider_login_api.py` (restoring `test_api.py` to 877 lines), restored `0755` mode on `deploy/proxy-entrypoint.sh`, and added `ErrorCode.LOGIN_IN_PROGRESS` to `_CONFLICT_CODES` (`6d7c79c`).
