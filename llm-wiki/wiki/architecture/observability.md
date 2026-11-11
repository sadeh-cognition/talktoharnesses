---
type: architecture
title: Observability
status: implemented
audiences:
  - developer
tags:
  - type/architecture
  - audience/developer
last_verified: 2026-08-20
verified_against_commit: bb3d2b755500fc663816d6cbd1a7cd7947a8920b
---

# Observability

The package instruments with the OpenTelemetry API only. Span and metric names, attributes, and recording helpers are fixed. Callers pass enums or allowlisted strings — never arbitrary attribute dictionaries or exception objects as payload.

The **library/wheel** stays API-only: with no SDK configured, its instrumentation is a no-op, and there is no package-owned `otel` extra. Secret-bearing fields are excluded from attributes.

The **host process** (`host/telemetry.py`) and every **split service** (`tth-<kind>/src/<pkg>/telemetry.py`) export traces, metrics, and logs by default via OTLP/HTTP. Set `OTEL_EXPORTER_OTLP_ENDPOINT=false` (or `0`, case-insensitive) to disable all signals; any other value is the collector endpoint, and unset uses the SDK default (`http://localhost:4318`). Because export is on by default, the SDK/exporter packages are required at startup (proxy dev group; split `[project].dependencies`) — missing packages raise a `RuntimeError` unless opted out. The host bridges both loguru and stdlib logging into the log exporter; splits bridge stdlib logging via a root-logger handler (uvicorn's own loggers do not propagate and are not exported). The proxy's `SandboxManager` injects the endpoint into split containers, rewriting unset/localhost values to `http://host.docker.internal:4318` with a `host-gateway` extra-hosts mapping.

Every loguru sink of the host (stderr and the log file in `src/talktoharnesses/django/http_logging.py`, the log exporter in `host/telemetry.py`) is added with `diagnose=False`. Loguru's default annotates each traceback line with the values of the variables on it, and on 2026-11-11 a failed sandbox preparation logged the start of the host's Claude access token that way, from the vault's parsed login file. Tracebacks keep their frames and source lines. The change stops new values from being logged and removes none: the two lines already in the host's `talktoharnesses.log` were masked in place, a collector that received the record still holds it, and the token stays valid until the host signs in again. `test_logged_tracebacks_never_show_variable_values` in `tests/unit/django/test_http_logging.py` and the ASGI import test in `tests/unit/test_host_telemetry.py` cover it. The splits and the gateway log through stdlib logging, whose tracebacks carry no values.

## Related

- [System context](system-context.md)
- [Technology stack](technology-stack.md)
- [Layered architecture](layered-architecture.md)
