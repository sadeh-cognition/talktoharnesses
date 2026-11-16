# syntax=docker/dockerfile:1
# The TalkToHarnesses proxy (tth-proxy) as a container, for single-host bundles
# such as a Docker Compose deployment beside Agentbahn. It drives the host's
# Docker daemon through the mounted socket and builds the split, gateway and
# policy images on that daemon when they are missing. deploy/README.md
# ("Running the proxy in a container") lists the mounts and variables.
#
# Build from the repo root:
#   TAG=v1 docker buildx bake proxy

ARG PYTHON_VERSION=3.12
ARG UV_VERSION=0.12.3
ARG DOCKER_VERSION=29.8.2

FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv

FROM docker:${DOCKER_VERSION}-cli AS docker-cli

FROM python:${PYTHON_VERSION}-slim-bookworm

# git resolves the repository of each mounted project; setpriv (util-linux,
# already in the base image) drops root in the entrypoint.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Static binaries: the docker CLI with the buildx plugin the image builds need.
COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker-cli /usr/local/libexec/docker/cli-plugins/docker-buildx \
    /usr/local/libexec/docker/cli-plugins/docker-buildx
COPY --from=uv /uv /usr/local/bin/uv

# The runtime is installed by root and stays read-only for the service user.
# Telemetry is off: the OpenTelemetry SDK lives in the dev dependency group,
# which the image leaves out (set OTEL_EXPORTER_OTLP_ENDPOINT in a derived
# image that installs it).
WORKDIR /app
ENV UV_PROJECT_ENVIRONMENT=/app/.venv \
    UV_NO_CACHE=1 \
    UV_PYTHON=/usr/local/bin/python3 \
    UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY tth-types ./tth-types
RUN uv sync --frozen --no-dev --extra django --no-install-project
# The package, the Django host, and the build contexts the proxy builds missing
# images from (docker-bake.hcl, tth-*/, deploy/), and nothing else: docs, the
# wiki and tests never change the image, so editing them leaves a running proxy
# alone (deploy/run-proxy.sh recreates it only for a new image).
COPY docker-bake.hcl ./
COPY src ./src
COPY host ./host
COPY deploy ./deploy
COPY tth-claude ./tth-claude
COPY tth-codex ./tth-codex
COPY tth-cursor ./tth-cursor
COPY tth-grok ./tth-grok
COPY tth-muse ./tth-muse
COPY tth-antigravity ./tth-antigravity
COPY tth-opencode ./tth-opencode
COPY tth-prime-agent ./tth-prime-agent
RUN uv sync --frozen --no-dev --extra django \
    && chmod 0755 deploy/proxy-entrypoint.sh deploy/build-splits.sh

ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    DJANGO_SETTINGS_MODULE=host.settings \
    TTH_DEBUG=0 \
    TTH_LOG_LEVEL=INFO \
    TTH_DB_PATH=/var/lib/tth/db/db.sqlite3 \
    TTH_DATABASE_URL= \
    TTH_SANDBOX_STATE_DIR=/var/lib/tth/sandboxes \
    TTH_LOG_FILE=/var/lib/tth/log/backend.log \
    TTH_SECRETS_DIR=/var/lib/tth/secrets \
    TTH_HOME=/home/tth \
    OTEL_EXPORTER_OTLP_ENDPOINT=false

EXPOSE 8010
HEALTHCHECK --interval=15s --timeout=5s --start-period=60s \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('TTH_PORT', '8010') + '/api/v1/health', timeout=4)"]
ENTRYPOINT ["/app/deploy/proxy-entrypoint.sh"]
CMD ["serve"]
