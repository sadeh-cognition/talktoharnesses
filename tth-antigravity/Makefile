.PHONY: lint serve

SERVE_HOST := 127.0.0.1
SERVE_PORT := 8118

lint:
	uv run pyrefly check
	uv run ruff check .
	uv run isort --check-only src

serve:
	DJANGO_SETTINGS_MODULE=tth_antigravity.settings uv run uvicorn tth_antigravity.asgi:application --host $(SERVE_HOST) --port $(SERVE_PORT)
