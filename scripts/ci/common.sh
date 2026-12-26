#!/usr/bin/env bash
# Shared CI helpers for ordinary CI and the release workflow.
set -euo pipefail

UV_VERSION="${UV_VERSION:-0.12.3}"
PYTHON_VERSION="${PYTHON_VERSION:-3.12}"
TTH_PYTEST_WORKERS="${TTH_PYTEST_WORKERS:-4}"

ci_setup() {
  local extras="${1:-django}"
  # shellcheck disable=SC2086
  uv sync --locked ${extras}
}

ci_static() {
  # Optional first argument selects a render_supported validation mode ("stable"
  # for the release gate).
  local validate="${1:-}"
  uv lock --check
  uv run ruff check .
  uv run ruff format --check .
  uv run pyrefly check
  uv run pytest tests/test_migration_drift.py -q --tb=short
  uv run python scripts/render_supported.py ${validate:+--validate "$validate"} --check
  uv run python scripts/check_split_drift.py
  uv run python host/manage.py wiki_lint --root llm-wiki
  uv run python scripts/render_dockerfiles.py --check
}

ci_test() {
  # Fast non-live root suite (no coverage overhead). Live suites are opt-in;
  # performance and packaging have their own CI gates.
  uv run pytest \
    -n auto \
    --maxprocesses="${TTH_PYTEST_WORKERS}" \
    --dist=worksteal \
    --ignore=tests/live \
    --ignore=tests/performance \
    --ignore=tests/test_packaging.py \
    "$@" \
    -q --tb=short
}

ci_coverage() {
  # Packaging exercises everything in subprocesses and contributes no coverage
  # here; it runs in ci_build.
  ci_test \
    --cov=talktoharnesses \
    --cov-report=term-missing \
    "$@"
}

ci_providers() {
  # Harness providers live in the top-level tth-<kind> split projects; this gate keeps
  # the proxy-side adapter/remote contract suites.
  uv run pytest \
    -n auto \
    --maxprocesses="${TTH_PYTEST_WORKERS}" \
    --dist=worksteal \
    tests/contract \
    tests/unit/remote \
    -q --tb=short
}

ci_postgres() {
  # Each xdist worker gets its own test database.
  uv run pytest \
    -n auto \
    --maxprocesses="${TTH_PYTEST_WORKERS}" \
    --dist=worksteal \
    tests/test_django_persistence.py \
    tests/test_phase8_persistence.py \
    tests/test_phase8_fts.py \
    tests/test_copy_database.py \
    tests/e2e/test_phase6_approvals_gate.py \
    tests/e2e/test_phase9_recovery_gate.py \
    tests/unit/django/test_approval_api.py \
    tests/unit/application/test_interaction_broker.py \
    tests/unit/application/test_command_processor_interactions.py \
    tests/unit/application/test_fencing.py \
    tests/unit/application/test_worker_coordinator.py \
    tests/unit/domain/test_interaction_answers.py \
    tests/unit/domain/test_approval_matching.py \
    -q --tb=short
}

ci_runtime_os() {
  uv run pytest \
    tests/runtime \
    tests/unit/remote/test_local_splits.py \
    tests/unit/remote/test_local_venv.py \
    tests/unit/remote/test_host_info.py \
    tests/unit/remote/test_sandbox_workspace.py \
    tests/test_provider_relay.py \
    -q --tb=short
  # The process supervisor every CLI harness shares, and the harness that runs commands itself.
  (cd tth-opencode && uv run pytest tests/runtime -q --tb=short)
  (cd tth-harness && uv run pytest -q --tb=short)
}

ci_performance() {
  uv run pytest -n 0 tests/performance -q --tb=short
}

ci_build() {
  rm -rf dist
  uv build --no-sources
  uv run pytest tests/test_packaging.py -q --tb=short
}

ci_stable_gate() {
  ci_static stable
  ci_coverage --cov-fail-under=91
  ci_providers
  ci_performance
  ci_build
}
