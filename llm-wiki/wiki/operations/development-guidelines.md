---
type: operation
title: Development Guidelines
status: maintained
audiences:
  - developer
tags:
  - type/operation
  - audience/developer
last_verified: 2026-11-15
verified_against_commit: 08e034bcb9148921da5b6ca56473163059b2374c
---

# Development Guidelines

After completing code changes, run `make lint` and resolve any reported issues before handing off. Typical local checks:

```bash
uv sync --extra host    # django, client and gateway: what host/ runs with
uv run ruff check .
uv run ruff format --check .
uv run pyrefly check
uv run pytest -n auto --maxprocesses=4 --dist=worksteal \
  --ignore=tests/live --ignore=tests/performance \
  --cov=talktoharnesses --cov-fail-under=91
```

`docs/test-run-times.md` is an append-only log of the non-live suites' wall
times: the root suite as the coverage gate runs it and each split's
`uv run pytest -q`. `uv run python scripts/record_test_times.py --note "..."`
runs them and appends one row per suite (`--suite` picks one); record a run
before and after a change meant to speed tests up, and never edit earlier rows.
Coverage measures through `sys.monitoring` (`core = "sysmon"` under
`[tool.coverage.run]`), which costs a fraction of the C tracer. The CI
PostgreSQL job turns `fsync` off on its throwaway service database, and the
provider and PostgreSQL gates run under xdist like the coverage gate.

Type checking uses Pyrefly with the `strict` preset, configured under
`[tool.pyrefly]` in the root and every split `pyproject.toml`; `make lint` in
the root and in each split runs `uv run pyrefly check`.

Build with `uv build --no-sources`. Public `__all__` surfaces are contract-tested. Core packages must import without Django.

Code vendored into the `tth-<kind>` splits (ACP transport, process supervisor,
path checks, the split HTTP surface) must stay identical across splits. The
static gate runs `python scripts/check_split_drift.py`; when you change one
copy, re-sync the others in the same change. The check also requires every
split to carry `tests/test_streaming_contract.py` and `tests/test_probe_reuse.py`.

## Related

- [Engineering development source](../../raw/engineering/development-guidelines.md)
- [Testing guidelines](testing-guidelines.md)
- [Layered architecture](../architecture/layered-architecture.md)
