# Strict Review — Round 02

- **Date:** 2026-12-10
- **Branch:** `perf/faster-tests`
- **Base:** `d70bef03`
- **Reviewed HEAD:** `06c28da3`
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** `perf/faster-tests` (test suite and CI wall-time optimizations)
- **User Decision:** `fix all, record and commit`

## Findings and Decisions

### 1. Eager `TTH_SPLIT_JOBS` validation crashes CLI parsing, and `record_test_times.py` keeps a redundant serial branch
- **Location:** `scripts/run_split_tests.py:L96-L105`, `scripts/record_test_times.py:L89-L100`
- **Summary:** Calling `_positive_jobs(os.environ.get("TTH_SPLIT_JOBS", "4"))` eagerly when building the parser crashes with an uncaught `ArgumentTypeError` even on `--help` or when `--jobs` overrides it, and `record_test_times.py` duplicates a serial `run_suite` loop while hardcoding `jobs=4`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Exported `DEFAULT_JOBS` and `positive_jobs` from `scripts/run_split_tests.py` and passed the raw `os.environ.get("TTH_SPLIT_JOBS", DEFAULT_JOBS)` string as `default=` so `argparse` validates it lazily with clean usage errors; added `--jobs` (sharing `TTH_SPLIT_JOBS` default) to `scripts/record_test_times.py` and collapsed its serial/parallel branch into a single `run_suites(..., jobs=1 if args.serial else args.jobs)` call (`b9944b1`).

### 2. Over-engineered multi-waiter `_FakeTimer` with an early-return bug in `wait_until_idle`
- **Location:** `tests/unit/application/test_delta_batcher.py:L57-L111`
- **Summary:** `_FakeTimer` maintains a multi-waiter list even though `DeltaBatcher` only ever has one task/sleep, and `wait_until_idle` would return early if one waiter woke while another stayed pending.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Collapsed `_FakeTimer` in `tests/unit/application/test_delta_batcher.py` to a single pending sleep slot (`_wake_at`, `_waiter`, `_parked`) asserting at most one concurrent waiter (`b9944b1`).

### 3. Copy-pasted thread/handshake orchestration in the two workspace-runner lock-contention tests
- **Location:** `tests/unit/remote/test_workspace_runner.py:L290-L355`
- **Summary:** `test_concurrent_runs_serialize_on_the_state_lock` and `test_kinds_sharing_a_directory_take_turns` duplicate the same ~25-line thread startup, handshake, sleep/alive assertion, and `try/finally` join block.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Extracted `_run_contending_pair` in `tests/unit/remote/test_workspace_runner.py` and reused it in both lock-contention tests (`b9944b1`).

### 4. Unnecessary `GHA_CACHE` conditional around `--load` in `deploy/build-splits.sh`
- **Location:** `deploy/build-splits.sh:L19-L24`
- **Summary:** `--load` is gated behind `GHA_CACHE=1` instead of passed unconditionally as in `ci.yml` and `external_proxy.py`, leaving local `docker-container` buildx runs unloaded.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Removed the `GHA_CACHE` conditional in `deploy/build-splits.sh` and passed `-f docker-bake.hcl --load` unconditionally (`b9944b1`).

### 5. `tests/conftest.py` checks runtime DB `NAME` instead of the test DB name before enabling template caching
- **Location:** `tests/conftest.py:L158-L164`
- **Summary:** `can_cache` checks `is_in_memory_db(default_connection.settings_dict["NAME"])` rather than `_get_test_db_name()`, mismatching Django's `_create_test_db` and `_restore_sqlite_template`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Updated `can_cache` in `tests/conftest.py` to check `default_connection.creation.is_in_memory_db(default_connection.creation._get_test_db_name())` (`b9944b1`).
