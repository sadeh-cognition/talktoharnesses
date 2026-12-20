#!/usr/bin/env python3
"""Render every tth-<kind>/Dockerfile (and .dockerignore) from one template.

The split images share everything except the harness CLI they embed. Keeping the
common instructions byte-identical, in the same order, lets BuildKit reuse the base
layers across all eight images in one bake run, and a ``--check`` run in the static
gate stops the copies drifting apart the way the vendored modules once did.

Usage: ``python scripts/render_dockerfiles.py [--check]``. Exit status 1 when a
rendered file is out of date (``--check``).
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path

from splits import KINDS, ROOT, SPLIT_BY_KIND

# Blocks are written at column 0 and joined with blank lines, so each one is a
# self-contained Dockerfile fragment without leading or trailing blank lines.

RTK_INSTALL = """\
# RTK (https://github.com/rtk-ai/rtk) rewrites shell commands to `rtk <cmd>` so
# the harness sees a token-trimmed version of the output. Pinned release binary.
ARG RTK_VERSION=0.49.0
RUN set -eu; case "$(uname -m)" in \\
      x86_64)  rtk_target=x86_64-unknown-linux-musl ;; \\
      aarch64) rtk_target=aarch64-unknown-linux-gnu ;; \\
      *) echo "unsupported architecture for rtk: $(uname -m)" >&2; exit 1 ;; \\
    esac; \\
    rtk_url="https://github.com/rtk-ai/rtk/releases/download/v${RTK_VERSION}"; \\
    curl -fsSL "${rtk_url}/rtk-${rtk_target}.tar.gz" | tar -xz -C /usr/local/bin rtk \\
    && chmod 0755 /usr/local/bin/rtk \\
    && rtk --version"""

CODEX_SYSTEM_CONFIG = """\
# The policy gateway admits Codex's model and usage routes, not its plugin
# catalog, ChatGPT Apps, analytics or remote control, so every Codex start made
# requests it denied. Turn those off by default and forbid remote control.
RUN mkdir -p /etc/codex \\
    && printf '[features]\\nplugins = false\\napps = false\\n\\n[analytics]\\nenabled = false\\n' \\
       > /etc/codex/config.toml \\
    && printf 'allow_remote_control = false\\n' > /etc/codex/requirements.toml \\
    && chmod 0644 /etc/codex/config.toml /etc/codex/requirements.toml"""

GROK_SYSTEM_CONFIG = """\
# Grok runs some shell commands without asking (its safe commands, and those
# its own sandbox confines), so the project command guard could not see them
# at approval time. A PreToolUse hook asks the guard before every shell
# command runs; hooks in this root-owned file are enforced, so a user's or a
# model's config cannot turn it off. -I keeps the hook's interpreter off the
# working directory, where the model can write modules it would import.
RUN mkdir -p /etc/grok \\
    && printf '%s\\n' '[[hooks.PreToolUse]]' 'matcher = "Bash|run_terminal_command"' \\
       '[[hooks.PreToolUse.hooks]]' 'type = "command"' \\
       'command = "/opt/tth/venv/bin/python"' \\
       'args = ["-I", "-m", "tth_grok.command_guard"]' 'timeout = 15' \\
       > /etc/grok/managed_config.toml \\
    && chmod 0644 /etc/grok/managed_config.toml
# A policy sandbox refuses a Grok image without this label: one built before
# the hook would run shell commands the guard never sees.
LABEL io.talktoharnesses.command-guard="pre-tool-use-hook\""""

CURSOR_INSTALL = """\
# Pinned versioned artifact (the cursor.com/install script always installs
# latest, which can run ahead of the adapter's verified matrix).
ARG CURSOR_VERSION=2026.10.22-27dcf5f
ARG CURSOR_DOWNLOADS=https://downloads.cursor.com/lab
RUN mkdir -p /opt/harness/cursor-agent \\
    && curl -fSL "${CURSOR_DOWNLOADS}/${CURSOR_VERSION}/linux/x64/agent-cli-package.tar.gz" \\
       | tar --strip-components=1 -xzf - -C /opt/harness/cursor-agent \\
    && chown -R ${UID}:${GID} /opt/harness \\
    && chmod -R a+rX /opt/harness
ENV TALKTOHARNESSES_CURSOR_EXECUTABLE=/opt/harness/cursor-agent/cursor-agent"""

OPENCODE_INSTALL = """\
ARG OPENCODE_VERSION=1.19.5
RUN npm install -g opencode-ai@${OPENCODE_VERSION} \\
    && chown -R ${UID}:${GID} /usr/lib/node_modules/opencode-ai
# OpenCode installs its plugin API on first launch. Seed it in the home image
# so a fresh policy scope can probe without a cold dependency installation.
RUN npm install --prefix /home/agent/.config/opencode --ignore-scripts --no-audit --no-fund \\
      @opencode-ai/plugin@${OPENCODE_VERSION} \\
    && chown -R ${UID}:${GID} /home/agent/.config"""

# Pinned versioned binary, checked against its SHA-256: x.ai/cli/install.sh
# installs the latest release by default, but the adapter validates Grok's ACP
# messages strictly, so an unverified release could break it on a rebuild.
# TTH refuses executables not owned by the effective UID, so the install is
# chowned to the service user.
GROK_INSTALL = """\
ARG GROK_VERSION=1.0.98
ARG GROK_DOWNLOADS=https://x.ai/cli
ARG GROK_SHA256_X86_64=769966e8394bd69cbb2c940c0ac83811838c6b9080480d86ad8aa5b045d84f30
ARG GROK_SHA256_AARCH64=5b9dffe50a9dce3228e1ecc6896262e3d3abb535806eee5a2fa1a600114a6ff2
RUN set -eu; case "$(uname -m)" in \\
      x86_64)  grok_arch=x86_64; grok_sha256="${GROK_SHA256_X86_64}" ;; \\
      aarch64) grok_arch=aarch64; grok_sha256="${GROK_SHA256_AARCH64}" ;; \\
      *) echo "unsupported architecture for grok: $(uname -m)" >&2; exit 1 ;; \\
    esac; \\
    mkdir -p /opt/harness/grok \\
    && curl -fSL -o /tmp/grok.gz \\
       "${GROK_DOWNLOADS}/grok-${GROK_VERSION}-linux-${grok_arch}.gz" \\
    && echo "${grok_sha256}  /tmp/grok.gz" | sha256sum -c - \\
    && gzip -dc /tmp/grok.gz > /opt/harness/grok/grok \\
    && rm /tmp/grok.gz \\
    && chmod 0755 /opt/harness/grok/grok \\
    && chown -R ${UID}:${GID} /opt/harness/grok \\
    && chmod -R a+rX /opt/harness/grok \\
    && /opt/harness/grok/grok --version | grep -qF "grok ${GROK_VERSION} "
ENV TALKTOHARNESSES_GROK_EXECUTABLE=/opt/harness/grok/grok"""

PRIME_AGENT_INSTALL = """\
# prime-agent is not published to the npm registry; releases ship as tarballs.
# Since 0.10 the package is only a launcher that installs the native build on
# its first run (the service user's install step below); the split runs that
# build directly.
ARG PRIME_AGENT_VERSION=0.10.2
ARG PRIME_AGENT_RELEASES=https://pub-728493de92a943e2a9b2d17b4719f318.r2.dev/releases
RUN npm install -g \\
      "${PRIME_AGENT_RELEASES}/v${PRIME_AGENT_VERSION}/prime-agent-${PRIME_AGENT_VERSION}.tgz" \\
    && mkdir -p /opt/harness/prime-agent \\
    && chown -R ${UID}:${GID} /usr/lib/node_modules/prime-agent /opt/harness/prime-agent"""

# Runs as the service user; the rationale lives in the template so it reaches
# the generated Dockerfile.
PRIME_AGENT_AGENT_INSTALL = """\
# The native build, its Python kernel venv and the uv-managed Python that venv
# runs on all land under /opt/harness, never under $HOME. A sandbox has no
# egress to download Python, and its home volume outlives image upgrades:
# Docker seeds a volume from the image only while it is empty, so a kernel kept
# in $HOME never reaches a scope created on an older image.
# UV_PYTHON_INSTALL_DIR is set for this step only, so agents' own uv keeps its
# defaults. The launcher installs the native build of its own package version
# (it passes PRIME_AGENT_VERSION to the installer, which checks the release's
# SHA256SUMS); the build fails, naming what it saw, unless the native build
# reports exactly the pin. The version is read as the split's probe reads it:
# stdout, else stderr, with an optional "prime-agent " and "v" prefix. The
# final check fails the build if the launcher put a kernel venv under $HOME
# after all. Telemetry stays off.
ENV PRIME_AGENT_RUST_PREFIX=/opt/harness/prime-agent \\
    PRIME_AGENT_KERNEL_VENV=/opt/harness/prime-agent/kernel-venv \\
    PRIME_AGENT_TELEMETRY=0 \\
    TALKTOHARNESSES_PRIME_AGENT_EXECUTABLE=/opt/harness/prime-agent/share/prime-agent/prime-agent
RUN UV_PYTHON_INSTALL_DIR=/opt/harness/prime-agent/python prime-agent --version \\
    && reported=$("${TALKTOHARNESSES_PRIME_AGENT_EXECUTABLE}" --version) \\
    && { test -n "${reported}" \\
         || reported=$("${TALKTOHARNESSES_PRIME_AGENT_EXECUTABLE}" --version 2>&1 >/dev/null); } \\
    && native_version=${reported#prime-agent } \\
    && native_version=${native_version#v} \\
    && { test "${native_version}" = "${PRIME_AGENT_VERSION}" \\
         || { echo "native prime-agent reports '${reported}'," \\
                   "the pin is ${PRIME_AGENT_VERSION}" >&2; \\
              false; }; } \\
    && test -x "${PRIME_AGENT_KERNEL_VENV}/bin/python" \\
    && ! test -e "${HOME}/.prime/agent/kernel-venv\""""

# Pinned versioned artifact, checked against its SHA-512: the antigravity.google
# install script always installs the latest release, but the adapter validates
# agy's ACP messages strictly, so an unverified release could break it on a
# rebuild. This is the archive the installer's manifest names for the release
# (antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests/
# linux_amd64.json); the installer's own last step, shell profile setup, is not
# needed. TTH refuses executables not owned by the effective UID, so the
# install is chowned to the service user. Self-updates cannot reach the
# release server: the sandbox gateway admits only the model routes.
_ANTIGRAVITY_SHA512 = (
    "83311d3f354567612dc16c1ae2ea9b503d6f6833aa4e138d39aa229da3f3bb99b0"
    "e4d7cca0bce4796b0060d6a51d8113eb7449ed5dc0e7900bf217107ea5bff9"
)
ANTIGRAVITY_INSTALL = f"""\
ARG ANTIGRAVITY_VERSION=1.5.14
ARG ANTIGRAVITY_BUILD=5302690847260672
ARG ANTIGRAVITY_SHA512={_ANTIGRAVITY_SHA512}
ARG ANTIGRAVITY_DOWNLOADS=https://storage.googleapis.com/antigravity-public/antigravity-cli
RUN mkdir -p /opt/harness/antigravity \\
    && release="${{ANTIGRAVITY_VERSION}}-${{ANTIGRAVITY_BUILD}}" \\
    && curl -fSL -o /tmp/agy.tar.gz \\
       "${{ANTIGRAVITY_DOWNLOADS}}/${{release}}/linux-x64/cli_linux_x64.tar.gz" \\
    && echo "${{ANTIGRAVITY_SHA512}}  /tmp/agy.tar.gz" | sha512sum -c - \\
    && tar -xzf /tmp/agy.tar.gz -C /opt/harness/antigravity antigravity \\
    && mv /opt/harness/antigravity/antigravity /opt/harness/antigravity/agy \\
    && rm /tmp/agy.tar.gz \\
    && chown -R ${{UID}}:${{GID}} /opt/harness/antigravity \\
    && chmod -R a+rX /opt/harness/antigravity \\
    && /opt/harness/antigravity/agy --version | grep -qF "${{ANTIGRAVITY_VERSION}}"
ENV TALKTOHARNESSES_ANTIGRAVITY_EXECUTABLE=/opt/harness/antigravity/agy"""

# Runs as the service user (the installer writes under $HOME).
MUSE_INSTALL = """\
ENV PATH=/home/agent/.local/bin:$PATH \\
    MUSE_NO_AUTO_UPDATE=1
RUN curl -fsSL https://dev.meta.ai/install.sh -o /tmp/install-muse.sh \\
    && bash /tmp/install-muse.sh \\
    && muse --version"""

DOCKERIGNORE = """\
.venv/
.git/
.pytest_cache/
.ruff_cache/
__pycache__/
*.pyc
.coverage
dist/
tests/
Dockerfile
.dockerignore
"""


@dataclass(frozen=True)
class Split:
    kind: str  # directory suffix, e.g. "prime-agent"
    extra_apt: tuple[str, ...] = ()
    root_installs: tuple[str, ...] = ()  # before USER agent
    agent_installs: tuple[str, ...] = ()  # as the service user
    root_config: tuple[str, ...] = ()  # as root, in the per-kind section


SPLITS: dict[str, Split] = {
    split.kind: split
    for split in (
        Split("grok", root_installs=(GROK_INSTALL, RTK_INSTALL), root_config=(GROK_SYSTEM_CONFIG,)),
        Split(
            "cursor",
            # Pyright's nodeenv Node needs libatomic.so.1 (not in slim).
            extra_apt=("libatomic1", "make", "ripgrep"),
            root_installs=(CURSOR_INSTALL, RTK_INSTALL),
        ),
        Split("codex", root_installs=(RTK_INSTALL,), root_config=(CODEX_SYSTEM_CONFIG,)),
        Split("claude", root_installs=(RTK_INSTALL,)),
        Split("opencode", root_installs=(OPENCODE_INSTALL, RTK_INSTALL)),
        Split(
            "prime-agent",
            root_installs=(PRIME_AGENT_INSTALL,),
            agent_installs=(PRIME_AGENT_AGENT_INSTALL,),
        ),
        Split("muse", root_installs=(RTK_INSTALL,), agent_installs=(MUSE_INSTALL,)),
        Split("antigravity", root_installs=(ANTIGRAVITY_INSTALL, RTK_INSTALL)),
        Split("harness", extra_apt=("ripgrep",)),
    )
}
assert tuple(SPLITS) == KINDS

# The service runtime. Root-owned and off PATH so nothing an agent runs in a
# mounted workspace (uv, pip, npm) can see or alter it; only the CMD and
# HEALTHCHECK name it, by absolute path.
SERVICE_VENV = "/opt/tth/venv"

# uv settings for building the service venv. They are scoped to the two RUN
# lines below instead of the image ENV so the agent's shell gets uv's dev-box
# defaults (a .venv in the project, interpreter downloads allowed).
#
# No BuildKit cache mount: policy image instructions (remote/custom_images.py)
# are built on the same builder, and a cache mount is shared mutable state that
# any build naming the same target can write. uv uses a throwaway cache instead,
# so nothing a policy build leaves behind can reach a harness image.
_SERVICE_UV_ENV = " ".join(
    (
        f"UV_PROJECT_ENVIRONMENT={SERVICE_VENV}",
        "UV_NO_CACHE=1",
        "UV_PYTHON=/usr/local/bin/python3",
        "UV_PYTHON_DOWNLOADS=never",
        "UV_LINK_MODE=copy",
    )
)

# The service user must not alias root (deploy/gateway.Dockerfile has the same check).
_REFUSE_ROOT_IDS = (
    'if [ "${{UID}}" = 0 ] || [ "${{GID}}" = 0 ]; then'
    " echo \"UID and GID must be the host user's, not root's: {user} would run as root\" >&2;"
    " exit 1; fi"
)


def _run(steps: list[str]) -> str:
    return "RUN " + " \\\n    && ".join(steps)


def _uv_sync(*extra: str) -> str:
    args = " ".join(("uv sync --frozen --no-dev --no-editable", *extra))
    return f"RUN {_SERVICE_UV_ENV} \\\n    {args}"


def render_dockerfile(split: Split) -> str:
    package = SPLIT_BY_KIND[split.kind].package
    apt = [
        "apt-get update",
        "apt-get install -y --no-install-recommends "
        + " ".join(("git", "curl", "ca-certificates", *split.extra_apt)),
        "curl -fsSL https://deb.nodesource.com/setup_${NODE_MAJOR}.x | bash -",
        "apt-get install -y --no-install-recommends nodejs",
        # pnpm/yarn shims; the managers themselves download on first use into
        # COREPACK_HOME, which the sandbox manager points at the /data volume.
        "corepack enable",
        "rm -rf /var/lib/apt/lists/*",
    ]
    command = [f"{SERVICE_VENV}/bin/python", "-m", "uvicorn", f"{package}.asgi:application"]
    command += ["--host", "0.0.0.0", "--port", "8010"]
    root_config = "".join(f"{step}\n\n" for step in split.root_config)

    blocks = [
        f"""\
# syntax=docker/dockerfile:1
# GENERATED by scripts/render_dockerfiles.py -- edit the template there, not here.
# Split service image for the {split.kind} harness. Build from the repo root with
#   docker buildx bake {split.kind}
# (docker-bake.hcl supplies the tth_types build context and the host UID/GID).

ARG PYTHON_VERSION=3.12
ARG UV_VERSION=0.12.3

FROM ghcr.io/astral-sh/uv:${{UV_VERSION}} AS uv

FROM python:${{PYTHON_VERSION}}-slim-bookworm

# Match the host user so agent-created files in mounted worktrees are owned
# by (and committable for) the host-side workflow worker.
ARG UID=1000
ARG GID=1000
# Node 22 is the last line that ships corepack; agents get node/npm/pnpm/yarn
# in every sandbox regardless of what the harness itself needs.
ARG NODE_MAJOR=22""",
    ]
    # Everything from here to the DJANGO_SETTINGS_MODULE line is shared between
    # the splits that take the same branch (extra apt packages, harness
    # installer). BuildKit keys RUN layers on their environment, so nothing per-kind
    # may be set above that line or the shared layers stop being shared.
    blocks += [
        "ENV PYTHONUNBUFFERED=1",
        _run(apt),
        # The host GID or UID can already exist in the base image (macOS's GID
        # 20 is Debian's dialout): reuse that group, and give agent the UID
        # alongside the existing user, rather than fail the build. Root's ids
        # are refused, which --non-unique would otherwise accept.
        _run(
            [
                _REFUSE_ROOT_IDS.format(user="agent"),
                "(getent group ${GID} >/dev/null || groupadd --gid ${GID} agent)",
                "useradd --non-unique --uid ${UID} --gid ${GID} --create-home"
                " --shell /bin/bash agent",
                "mkdir -p /data",
                "chown ${UID}:${GID} /data",
            ]
        ),
        _run(
            [
                'git config --system user.name "Sandbox Agent"',
                'git config --system user.email "agent-sandbox@localhost"',
                'git config --system safe.directory "*"',
            ]
        ),
        """\
# Plain uv for agents working in mounted projects. No UV_* settings are exported:
# the service venv below is built with its own, and an image-wide
# UV_PROJECT_ENVIRONMENT once let an agent's `uv run` replace the service venv.
COPY --from=uv /uv /bin/uv""",
        *split.root_installs,
        "USER agent\nENV HOME=/home/agent",
        *split.agent_installs,
        f"""\
# Per-kind from here on. Layers are ordered by change frequency: locked
# third-party dependencies, then the shared schemas, then the service source.
ENV DJANGO_SETTINGS_MODULE={package}.settings

# The service runtime is installed by root into {SERVICE_VENV}, which stays
# off PATH and read-only for the service user. Executable-ownership checks
# only apply to the process-bound harness CLIs installed above, never to the
# venv (the SDK-managed kinds have no checked executable).
USER root
{root_config}# uv.lock pins tth-types as ../tth-types relative to the project directory.
WORKDIR /app/service
COPY pyproject.toml README.md uv.lock ./
{_uv_sync("--no-install-project --no-install-package tth-types")}
COPY --from=tth_types pyproject.toml README.md uv.lock ../tth-types/
COPY --from=tth_types src ../tth-types/src
COPY src ./src
{_uv_sync()}
USER agent

EXPOSE 8010
HEALTHCHECK --interval=15s --timeout=3s --start-period=20s \\
    CMD curl -fsS http://127.0.0.1:8010/v1/health || exit 1
CMD {json.dumps(command)}""",
    ]
    return "\n\n".join(blocks) + "\n"


def rendered_files() -> dict[Path, str]:
    files = {ROOT / "tth-types" / ".dockerignore": DOCKERIGNORE}
    for split in SPLITS.values():
        root = SPLIT_BY_KIND[split.kind].root
        files[root / "Dockerfile"] = render_dockerfile(split)
        files[root / ".dockerignore"] = DOCKERIGNORE
    return files


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="fail if any rendered file is stale")
    args = parser.parse_args()
    stale: list[str] = []
    for path, rendered in rendered_files().items():
        current = path.read_text() if path.exists() else None
        if rendered == current:
            continue
        if args.check:
            stale.append(str(path.relative_to(ROOT)))
        else:
            path.write_text(rendered)
            print(f"rendered {path.relative_to(ROOT)}")
    if stale:
        print("split Dockerfiles are out of date; run scripts/render_dockerfiles.py to regenerate:")
        print("\n".join(f"  {path}" for path in stale))
        return 1
    if args.check:
        print("split Dockerfiles are up to date")
    return 0


if __name__ == "__main__":
    sys.exit(main())
