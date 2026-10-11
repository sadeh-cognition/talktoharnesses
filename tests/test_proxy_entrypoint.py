"""The proxy container's entrypoint hands only its own data directories to HOST_UID."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

ENTRYPOINT = Path(__file__).resolve().parents[1] / "deploy" / "proxy-entrypoint.sh"


def _functions(*names: str) -> str:
    """The shell definitions of ``names`` from the entrypoint, without its main body."""
    script = ENTRYPOINT.read_text()
    return "\n".join(
        match.group(0)
        for name in names
        if (match := re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", script, re.M | re.S))
    )


def _run(snippet: str, tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    chown = bin_dir / "chown"
    chown.write_text(f'#!/bin/sh\necho "chown $*" >> {tmp_path / "calls"}\n')
    chown.chmod(0o755)
    return subprocess.run(
        ["bash", "-c", _functions("fail", "dedicated", "own") + "\n" + snippet],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", **env},
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize("directory", ["/", "/var", "/var/log", "/tmp", "/etc/tth", "/app/data"])
def test_system_directories_are_refused(tmp_path: Path, directory: str) -> None:
    result = _run(f'own TTH_LOG_FILE "{directory}" 1000:1000', tmp_path)

    assert result.returncode != 0
    assert "TTH_LOG_FILE must be in a directory of its own" in result.stderr
    assert not (tmp_path / "calls").exists()


def test_a_directory_holding_a_project_root_is_refused(tmp_path: Path) -> None:
    home = tmp_path / "home"
    result = _run(
        f'own TTH_DB_PATH "{home}" 1000:1000', tmp_path, TTH_SANDBOX_MOUNT_ROOTS=f"{home}/dev"
    )

    assert result.returncode != 0 and "holds the project root" in result.stderr


def test_a_dedicated_directory_is_created_and_handed_over(tmp_path: Path) -> None:
    data = tmp_path / "data" / "db"

    result = _run(f'own TTH_DB_PATH "{data}" 4242:4242', tmp_path)

    assert result.returncode == 0, result.stderr
    assert data.is_dir()
    assert (tmp_path / "calls").read_text().split() == ["chown", "-R", "4242:4242", str(data)]


def test_a_directory_that_cannot_be_handed_over_is_left_as_is(tmp_path: Path) -> None:
    (tmp_path / "bin").mkdir()
    failing = tmp_path / "bin" / "chown"
    data = tmp_path / "secrets"

    result = _run(
        f'printf "#!/bin/sh\\nexit 1\\n" > {failing}; own TTH_SECRETS_DIR "{data}" 4242:4242',
        tmp_path,
    )

    assert result.returncode == 0, result.stderr
    assert "cannot hand" in result.stderr


def test_the_proxy_image_leaves_local_data_out_anywhere_in_the_tree() -> None:
    """``COPY . .`` would otherwise take in host/db.sqlite3 with users and conversations."""
    patterns = (ENTRYPOINT.parents[1] / ".dockerignore").read_text().splitlines()

    for pattern in ("**/*.sqlite3*", "**/*.jsonl", "**/*.log", "**/.env"):
        assert pattern in patterns
