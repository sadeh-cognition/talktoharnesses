#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=scripts/ci/common.sh
source "${ROOT}/scripts/ci/common.sh"

usage() {
  echo "usage: $0 {static|test|coverage|providers|postgres|runtime-os|performance|build|stable-gate} [args...]" >&2
  exit 2
}

[[ $# -ge 1 ]] || usage
gate="$1"
shift
case "$gate" in
  static) ci_static "$@" ;;
  test) ci_test "$@" ;;
  coverage) ci_coverage "$@" ;;
  providers) ci_providers "$@" ;;
  postgres) ci_postgres "$@" ;;
  runtime-os) ci_runtime_os "$@" ;;
  performance) ci_performance "$@" ;;
  build) ci_build "$@" ;;
  stable-gate) ci_stable_gate "$@" ;;
  *) usage ;;
esac
