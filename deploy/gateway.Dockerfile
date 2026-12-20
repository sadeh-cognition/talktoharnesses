FROM ghcr.io/astral-sh/uv:0.12.3 AS uv
FROM python:3.12-slim-bookworm
COPY --from=uv /uv /usr/local/bin/uv
ARG UID=1000
ARG GID=1000
# Reuse a host GID or UID the base image already has (macOS's GID 20 is dialout),
# but never root's: --non-unique would accept them.
RUN if [ "${UID}" = 0 ] || [ "${GID}" = 0 ]; then echo "UID and GID must be the host user's, not root's: gateway would run as root" >&2; exit 1; fi \
    && (getent group ${GID} >/dev/null || groupadd --gid ${GID} gateway) \
    && useradd --non-unique --uid ${UID} --gid ${GID} --create-home gateway
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY tth-types ./tth-types
COPY src ./src
RUN uv sync --frozen --no-dev --extra gateway
USER gateway
ENV PATH=/app/.venv/bin:$PATH
# The proxy refuses a policy with local services, or TTH_GATEWAY_LOG_DENIED_PATHS,
# or a policy listing a kind added since the label (kind-<kind>), or a Claude
# Code sandbox on a login file (claude-login-entry), on a gateway image without
# the feature (remote/isolated_sandbox.py GATEWAY_FEATURES_LABEL).
LABEL io.talktoharnesses.gateway-features="local-services,denied-paths,kind-antigravity,claude-login-entry,provider-relay"
ENTRYPOINT ["python", "-m", "talktoharnesses.gateway.server", "/state/config.json"]
