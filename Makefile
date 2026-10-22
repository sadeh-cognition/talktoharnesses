.PHONY: backend backend-stop backend-logs lint

# The proxy runs in its image (deploy/run-proxy.sh); BACKEND_PORT is its loopback port.
BACKEND_PORT := 8010

lint:
	uv run pyrefly check
	uv run ruff check .
	uv run isort --check-only src

backend:
	TTH_PORT=$(BACKEND_PORT) deploy/run-proxy.sh

backend-stop:
	deploy/run-proxy.sh stop

backend-logs:
	deploy/run-proxy.sh logs
