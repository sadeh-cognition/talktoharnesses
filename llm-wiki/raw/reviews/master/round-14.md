# Strict Review — Round 14

- **Date:** 2026-12-21
- **Branch:** `master`
- **Base:** `f26f615916dd98fe1e83a1a01d23fd02f5ef584a`
- **Reviewed HEAD:** `f26f615916dd98fe1e83a1a01d23fd02f5ef584a` (working tree)
- **Harness / Model:** Antigravity / Gemini
- **Feature / Requirement:** Uncommitted working tree changes (Windows import portability, POSIX host guards, and Windows mount-root splitting; reviewed alongside `agentbahn` Round 46)
- **User Decision:** fix all (without committing)

## Findings and Decisions

### 1. Delete the 38-line `_split_mount_roots` character loop from the 1,064-line `sandbox.py` and replace it with a 4-line regex in `sandbox_mounts.py`
- **Location:** `src/talktoharnesses/remote/sandbox.py:L103-L138`, `src/talktoharnesses/remote/sandbox_mounts.py:L1-L66`, `tests/unit/remote/test_windows_portability.py:L125-L148`
- **Summary:** `_split_mount_roots` grew the already >1k-line `sandbox.py` from 1,025 to 1,064 lines with a 38-line nested character state machine (which also drops `:` on `"C::D:\\work"`) instead of a short regex helper in `sandbox_mounts.py`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree — removed `_split_mount_roots` and unused `sys` import from `src/talktoharnesses/remote/sandbox.py` (returning it to 1,025 lines), added the regex-based `split_mount_roots()` in `src/talktoharnesses/remote/sandbox_mounts.py`, and added `C:;D:\work` and `C::D:\work` cases in `tests/unit/remote/test_windows_portability.py`.

### 2. Replace untyped `import_fcntl() -> Any` with a typed `flock_exclusive()` helper and guard before creating `.locks/` directories
- **Location:** `src/talktoharnesses/remote/_posix.py:L27-L32`, `src/talktoharnesses/remote/scope_layout.py:L83-L92`, `src/talktoharnesses/remote/custom_images.py:L134-L144`, `src/talktoharnesses/remote/mcp_relay.py:L110-L115`
- **Summary:** `import_fcntl() -> Any` leaks an untyped module handle into three modules and repeats `LOCK_EX | LOCK_NB` / `BlockingIOError` plumbing, while `ScopeLayout.locked()` and `image_lock()` create `.locks/` directories on disk before failing on Windows.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree — replaced `import_fcntl() -> Any` with typed `flock_exclusive(file: IO[Any], *, blocking: bool = True) -> bool` in `src/talktoharnesses/remote/_posix.py`, guarded `ScopeLayout.locked()`, `custom_images.image_lock()`, and `mcp_relay.register_mcp_servers()` with `ensure_posix_host()` before creating lock directories or files, and asserted in `tests/unit/remote/test_windows_portability.py` that `tmp_path` stays empty when Windows guards fail.

### 3. `gateway/server.py` `fcntl` deferral has no portability test coverage
- **Location:** `src/talktoharnesses/gateway/server.py:L269-L273`, `src/talktoharnesses/gateway/server.py:L592-L595`, `tests/unit/remote/test_windows_portability.py:L19-L74`
- **Summary:** `gateway/server.py` deferred `import fcntl` so Windows can import `GatewayConfig`, but `test_remote_modules_import_without_fcntl` never imports `talktoharnesses.gateway.server` or `GatewayConfig`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree — added `from talktoharnesses.gateway.server import GatewayConfig` to `test_remote_modules_import_without_fcntl` in `tests/unit/remote/test_windows_portability.py`.
