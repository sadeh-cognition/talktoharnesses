.PHONY: backend backend-stop backend-logs lint test test-cov test-splits test-all

# The proxy runs in its image (deploy/run-proxy.sh); BACKEND_PORT is its loopback port.
BACKEND_PORT := 8010
TEST_WORKERS ?= 4

lint:
	uv run pyrefly check
	uv run ruff check .
	uv run isort --check-only src

# Fast local root test suite (no coverage overhead, packaging excluded).
test:
	uv run pytest -n auto --maxprocesses=$(TEST_WORKERS) --dist=worksteal \
		--ignore=tests/live --ignore=tests/performance --ignore=tests/test_packaging.py \
		-q --tb=short

test-cov:
	TTH_PYTEST_WORKERS=$(TEST_WORKERS) bash scripts/ci/run.sh coverage

test-splits:
	uv run python scripts/run_split_tests.py

test-all: test test-splits

backend:
	TTH_PORT=$(BACKEND_PORT) deploy/run-proxy.sh

backend-stop:
	deploy/run-proxy.sh stop

backend-logs:
	deploy/run-proxy.sh logs
