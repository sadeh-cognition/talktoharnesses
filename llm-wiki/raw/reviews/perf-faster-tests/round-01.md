# Strict Review — Round 01

- **Date:** 2026-12-10
- **Branch:** `perf/faster-tests`
- **Base:** `d70bef03`
- **Reviewed HEAD:** `bbbaa13a`
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** `perf/faster-tests` (test suite and CI wall-time optimizations)
- **User Decision:** `fix all, record and commit`

## Findings and Decisions

### 1. Custom `django_db_setup` reimplements `pytest-django` internals, leaks SQLite connections, and lacks corrupt-cache recovery
- **Location:** `tests/conftest.py:L77-L203`
- **Summary:** Replacing `django_db_setup` imports private `pytest-django` helpers, duplicates `setup_databases`/`teardown_databases`, fails to close `sqlite3.connect` handles, has no fallback for a corrupt template, and leaves raw files in `/tmp`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Replaced the custom `django_db_setup` override with a hook on `create_test_db` via `pytest-django`'s public `django_db_modify_db_settings` fixture, wrapped `sqlite3.connect` in `contextlib.closing`, moved templates into a `0o700` per-user directory keyed by migrations + Django/SQLite versions + `AUTH_USER_MODEL`/`DEFAULT_AUTO_FIELD`, and added fallback rebuild on `sqlite3.DatabaseError`/`OSError` (`8f53a6a`).

### 2. Brittle `request.node.name` special case in `_no_conflict_sleep`
- **Location:** `tests/unit/application/test_conflict_retry.py:L32-L41`
- **Summary:** Patching `conflict_backoff` instead of `conflict_retry.asyncio.sleep` forced an ad-hoc `request.node.name == ...` bypass and skipped exercising `conflict_backoff` in other tests.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Patched `conflict_retry.asyncio.sleep` to a no-op coroutine in `_no_conflict_sleep` and removed the `request.node.name` special case (`8f53a6a`).

### 3. Duplicated split-suite runner and three copies of the root pytest invocation
- **Location:** `scripts/run_split_tests.py:L1-L73`, `scripts/record_test_times.py:L24-L149`, `Makefile:L15-L26`, `scripts/ci/common.sh:L34-L46`
- **Summary:** `run_split_tests.py` duplicates split discovery, `VIRTUAL_ENV` stripping, concurrent execution, and reporting from `record_test_times.py` (with weaker summary parsing), while root pytest ignore/worker args are copy-pasted across `common.sh`, `Makefile`, and `record_test_times.py`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Consolidated split discovery, summary parsing, and parallel execution into shared helpers (`discover_splits`, `run_suite`, `run_suites`, `SuiteResult`) in `scripts/run_split_tests.py` with `--jobs >= 1` validation, reused them from `scripts/record_test_times.py`, and defined shared root pytest flags once via `ci_test` in `scripts/ci/common.sh` + `scripts/ci/run.sh` used by `Makefile`, `ci_coverage`, and `record_test_times.py` (`8f53a6a`).

### 4. Fragmented fake sleepers with magic `range(5)` yields and inconsistent production test hooks
- **Location:** `tests/runtime/test_runtime_manager.py:L1295-L1317`, `tests/unit/application/test_delta_batcher.py:L56-L88`, `tests/unit/application/test_readiness.py:L303-L349`, `src/talktoharnesses/runtime/manager.py:L152`, `src/talktoharnesses/application/delta_batcher.py:L50-L58`
- **Summary:** `_FakeTimer.settle()` and `_IdleSleeper.step()` rely on magic `range(5)` yield loops (forcing `_reaped_within` polling after `step()`), `test_readiness.py` duplicates two `fake_sleep` closures, `RuntimeManager` uses `idle_sleep=` instead of `sleep=`, and `DeltaBatcher` keeps a dead `clock=` parameter.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Made `_IdleSleeper.step()` and `_FakeTimer.wait_until_idle()` synchronize deterministically on task completion or sleep registration (deleting both `range(5)` loops and `_reaped_within`), extracted `_record_sleeps_until` in `tests/unit/application/test_readiness.py`, renamed `RuntimeManager`'s parameter to `sleep=`, and removed the unused `clock` parameter from `DeltaBatcher` (`8f53a6a`).

### 5. `host/config.py` splits out primitives while duplicating settings assembly in `test_host_settings.py`
- **Location:** `host/config.py:L1-L132`, `host/settings.py:L27-L33`, `tests/unit/test_host_settings.py:L77-L85`
- **Summary:** `host/settings.py` wires `TTH_DEBUG`, key names, and defaults inline, and `test_host_settings.py` duplicates that wiring in `_resolve_values`, so unit tests do not verify the real assembly.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Added frozen `HostConfig` and `load_host_config(environ, *, base_dir)` to `host/config.py`, simplified `host/settings.py` to unpack that single call, and removed `_resolve_values` from `tests/unit/test_host_settings.py` in favor of testing `load_host_config` directly (`8f53a6a`).

### 6. Untested `/proc` scanner bolted into `_group_alive`, plus weakened lock-contention tests
- **Location:** `src/talktoharnesses/remote/workspace_runner.py:L279-L310`, `tests/unit/remote/test_workspace_runner.py:L284-L322`
- **Summary:** `_group_alive` scans all `/proc/<pid>/stat` entries every 50ms with no unit tests for zombie filtering or error paths, and shortening two subprocess lock tests to `sleep 0.05` lets startup jitter prevent real lock contention.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Extracted `_parse_proc_stat` and `_has_live_proc_member` (using streaming `os.scandir` for early short-circuit) in `src/talktoharnesses/remote/workspace_runner.py`, added direct unit tests for parens in `comm`, zombie/dead states, missing `/proc`, and `PermissionError`, and replaced the `sleep 0.05` race in the two lock-contention tests with an explicit `entered`/`release` handshake asserting the second worker blocks (`8f53a6a`).

### 7. CI `live-infra` bypasses `deploy/build-splits.sh` and copy-pastes 10 bake cache flags
- **Location:** `.github/workflows/ci.yml:L223-L238`
- **Summary:** Inline `docker buildx bake` commands stop CI from exercising `deploy/build-splits.sh` and repeat `--set <target>.cache-from`/`cache-to` five times.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Added a `GHA_CACHE` variable to `docker-bake.hcl` configuring per-target GHA cache-from/cache-to declaratively, added `--load` when `GHA_CACHE=1` in `deploy/build-splits.sh`, and simplified `.github/workflows/ci.yml` back to calling `./deploy/build-splits.sh` with `GHA_CACHE: "1"` (validated with `docker buildx bake --print` for both `GHA_CACHE=0` and `GHA_CACHE=1`) (`8f53a6a`).

### 8. Partial-init leak in `_template_repo()`
- **Location:** `tests/sandbox_policy_fixtures.py:L42-L48`
- **Summary:** `_TEMPLATE_DIR` is assigned before `_create_repo(...)` finishes, so a failure on first init leaves subsequent calls copying an incomplete directory.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Initialized the template directory in a local variable, cleaned it up on any exception from `_create_repo`, and assigned `_TEMPLATE_DIR` + registered `atexit` only after `_create_repo` succeeds (`8f53a6a`).
