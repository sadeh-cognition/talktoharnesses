"""Split image contract: the service runtime stays invisible to sandboxed agents."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from render_dockerfiles import SERVICE_VENV, SPLITS, render_dockerfile  # noqa: E402

_PER_KIND_MARKER = "# Per-kind from here on."


def _env_lines(dockerfile: str) -> list[str]:
    """Every ``ENV`` instruction with its continuation lines, joined."""
    lines: list[str] = []
    current: list[str] = []
    for raw in dockerfile.splitlines():
        if current:
            current.append(raw.strip())
            if not raw.rstrip().endswith("\\"):
                lines.append(" ".join(current))
                current = []
            continue
        if raw.startswith("ENV "):
            current = [raw.strip()]
            if not raw.rstrip().endswith("\\"):
                lines.append(raw.strip())
                current = []
    return lines


@pytest.mark.parametrize("kind", list(SPLITS))
def test_image_exports_no_uv_settings_and_keeps_the_venv_off_path(kind: str) -> None:
    dockerfile = render_dockerfile(SPLITS[kind])

    for env in _env_lines(dockerfile):
        assert "UV_" not in env, env
        assert SERVICE_VENV not in env, env
        assert "/opt/venv" not in env, env
    assert "UV_PROJECT_ENVIRONMENT=/opt/venv" not in dockerfile


@pytest.mark.parametrize("kind", list(SPLITS))
def test_service_runtime_is_root_owned_and_started_by_absolute_path(kind: str) -> None:
    dockerfile = render_dockerfile(SPLITS[kind])
    per_kind = dockerfile.split(_PER_KIND_MARKER, 1)[1]

    assert per_kind.count("USER root") == 1
    assert per_kind.rstrip().endswith("]")
    assert re.search(
        r'^CMD \["' + re.escape(SERVICE_VENV) + r'/bin/python", "-m", "uvicorn"', per_kind, re.M
    )
    assert "USER agent\n\nEXPOSE 8010" in per_kind
    assert per_kind.count(f"UV_PROJECT_ENVIRONMENT={SERVICE_VENV}") == 2
    # uv's cache is thrown away, so it lands neither in the image nor under the
    # service user's home (a volume).
    assert per_kind.count("UV_NO_CACHE=1") == 2
    assert "UV_CACHE_DIR" not in per_kind
    assert "/home/agent/.cache" not in per_kind
    assert "chown" not in per_kind


@pytest.mark.parametrize(
    "dockerfile",
    [
        *(pytest.param(render_dockerfile(split), id=kind) for kind, split in SPLITS.items()),
        pytest.param((ROOT / "deploy" / "gateway.Dockerfile").read_text(), id="gateway"),
    ],
)
def test_images_read_no_build_cache_a_policy_build_can_write(dockerfile: str) -> None:
    """Policy image instructions build on the same BuildKit, so no shared cache mounts."""
    assert "--mount" not in dockerfile


@pytest.mark.parametrize("kind", list(SPLITS))
def test_every_image_carries_node_corepack_and_uv_for_agents(kind: str) -> None:
    dockerfile = render_dockerfile(SPLITS[kind])

    assert "ARG NODE_MAJOR=22" in dockerfile
    assert "apt-get install -y --no-install-recommends nodejs" in dockerfile
    assert "corepack enable" in dockerfile
    assert "COPY --from=uv /uv /bin/uv" in dockerfile
    assert "agentbahn" not in dockerfile.lower()


def test_common_prefix_is_shared_between_kinds_with_the_same_installs() -> None:
    """BuildKit only reuses layers when the instructions above them are identical."""

    def prefix(kind: str) -> str:
        dockerfile = render_dockerfile(SPLITS[kind])
        head = dockerfile.split(_PER_KIND_MARKER, 1)[0]
        return head.replace(f"the {kind} harness", "the KIND harness").replace(
            f"bake {kind}", "bake KIND"
        )

    # codex and claude differ only in their package name, which is per-kind.
    assert prefix("codex") == prefix("claude")

    # The apt layer (everything before the harness installer) is shared by
    # every kind without extra apt packages.
    def apt_layer(kind: str) -> str:
        return prefix(kind).split("COPY --from=uv /uv /bin/uv", 1)[0]

    layers = {apt_layer(kind) for kind in SPLITS if not SPLITS[kind].extra_apt}
    assert len(layers) == 1


def test_codex_image_turns_off_requests_the_gateway_denies() -> None:
    per_kind = render_dockerfile(SPLITS["codex"]).split(_PER_KIND_MARKER, 1)[1]

    assert "plugins = false" in per_kind
    assert "allow_remote_control = false" in per_kind


def test_rendered_dockerfiles_are_current() -> None:
    for kind, split in SPLITS.items():
        rendered = (ROOT / f"tth-{kind}" / "Dockerfile").read_text()
        assert rendered == render_dockerfile(split), f"tth-{kind}/Dockerfile is stale"


@pytest.mark.parametrize(
    "stdout,stderr,status,accepted",
    [
        ("0.10.2", "", 0, True),
        ("prime-agent 0.10.2", "", 0, True),
        ("v0.10.2", "", 0, True),
        ("prime-agent v0.10.2", "", 0, True),
        ("", "0.10.2", 0, True),
        ("0.10.2", "a warning", 0, True),
        ("0.10.20", "", 0, False),
        ("0.10.2-rc1", "", 0, False),
        ("0.10.3", "", 0, False),
        ("prime-agent 0.10.3", "", 0, False),
        ("", "0.10.3", 0, False),
        ("0.10.2", "", 42, False),
        ("", "", 0, False),
    ],
)
def test_prime_agent_build_requires_exact_version_and_success(
    tmp_path: Path, stdout: str, stderr: str, status: int, accepted: bool
) -> None:
    """The build reads the native version as the split's probe does, and pins it exactly."""
    dockerfile = render_dockerfile(SPLITS["prime-agent"])
    instruction = next(
        block
        for block in re.split(r"\n(?=[A-Z]+ )", dockerfile)
        if block.startswith("RUN UV_PYTHON_INSTALL_DIR=")
    )
    command = instruction.removeprefix("RUN ").replace("\\\n", " ")
    launcher = tmp_path / "prime-agent"
    launcher.write_text("#!/bin/sh\nexit 0\n")
    launcher.chmod(0o755)
    native = tmp_path / "native"
    native.write_text(
        "#!/bin/sh\n"
        + (f"printf '%s\\n' '{stdout}'\n" if stdout else "")
        + (f"printf '%s\\n' '{stderr}' >&2\n" if stderr else "")
        + f"exit {status}\n"
    )
    native.chmod(0o755)
    kernel = tmp_path / "kernel"
    (kernel / "bin").mkdir(parents=True)
    (kernel / "bin" / "python").touch(mode=0o755)
    result = subprocess.run(
        ["/bin/sh", "-c", command],
        env={
            "PATH": f"{tmp_path}:/usr/bin:/bin",
            "HOME": str(tmp_path / "home"),
            "PRIME_AGENT_VERSION": "0.10.2",
            "TALKTOHARNESSES_PRIME_AGENT_EXECUTABLE": str(native),
            "PRIME_AGENT_KERNEL_VENV": str(kernel),
        },
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) is accepted, result.stderr
    if not accepted and status == 0:
        assert "the pin is 0.10.2" in result.stderr


def _user_creation(dockerfile: str) -> str:
    """The shell command of the ``RUN`` instruction that creates the service user."""
    instruction = next(
        block
        for block in re.split(r"\n(?=[A-Z]+ )", dockerfile)
        if block.startswith("RUN ") and "useradd" in block
    )
    return instruction.removeprefix("RUN ").replace("\\\n", " ")


@pytest.mark.parametrize(
    "dockerfile",
    [
        pytest.param(render_dockerfile(SPLITS["claude"]), id="split"),
        pytest.param((ROOT / "deploy" / "gateway.Dockerfile").read_text(), id="gateway"),
    ],
)
@pytest.mark.parametrize("existing", [True, False])
def test_user_creation_reuses_a_host_gid_the_base_image_has(
    tmp_path: Path, dockerfile: str, existing: bool
) -> None:
    """macOS hosts pass GID 20, which Debian already names dialout."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls"
    for tool in ("groupadd", "useradd", "mkdir", "chown"):
        stub = bin_dir / tool
        stub.write_text(f'#!/bin/sh\necho "{tool} $*" >> {log}\n')
        stub.chmod(0o755)
    getent = bin_dir / "getent"
    found = "true" if existing else "false"
    getent.write_text(f'#!/bin/sh\necho "getent $*" >> {log}\n[ "$2" = 20 ] && {found}\n')
    getent.chmod(0o755)
    command = _user_creation(dockerfile).replace("${GID}", "20").replace("${UID}", "501")

    subprocess.run(
        ["/bin/sh", "-ec", command],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
        check=True,
    )

    calls = log.read_text().splitlines()
    assert ("groupadd --gid 20" in " ".join(calls)) is not existing
    useradd = next(call for call in calls if call.startswith("useradd "))
    # By number, whichever name the group has; a UID the image has is shared.
    assert "--gid 20" in useradd and "--uid 501" in useradd and "--non-unique" in useradd


@pytest.mark.parametrize(
    "dockerfile",
    [
        pytest.param(render_dockerfile(SPLITS["claude"]), id="split"),
        pytest.param((ROOT / "deploy" / "gateway.Dockerfile").read_text(), id="gateway"),
    ],
)
@pytest.mark.parametrize(("uid", "gid"), [("0", "1000"), ("1000", "0")])
def test_user_creation_refuses_root_ids(
    tmp_path: Path, dockerfile: str, uid: str, gid: str
) -> None:
    """--non-unique would otherwise let the service user alias root."""
    log = tmp_path / "calls"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("getent", "groupadd", "useradd", "mkdir", "chown"):
        stub = bin_dir / tool
        stub.write_text(f'#!/bin/sh\necho "{tool} $*" >> {log}\n')
        stub.chmod(0o755)
    command = _user_creation(dockerfile).replace("${GID}", gid).replace("${UID}", uid)

    result = subprocess.run(
        ["/bin/sh", "-ec", command],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert "not root's" in result.stderr
    assert not log.exists()
