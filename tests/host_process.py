"""Isolate subprocesses that import the repository's Django host."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def run_host_script(
    tmp_path: Path,
    script: str,
    *,
    cwd: Path = REPO_ROOT,
    timeout: float = 120,
    **overrides: str,
) -> subprocess.CompletedProcess[str]:
    env_file = tmp_path / "empty.env"
    env_file.write_text("", encoding="utf-8")
    env = {name: os.environ[name] for name in ("PATH", "SYSTEMROOT") if name in os.environ}
    env.update(
        {
            "HOME": str(tmp_path),
            "USERPROFILE": str(tmp_path),
            "TTH_ENV_FILE": str(env_file),
            "TTH_DB_PATH": str(tmp_path / "tth.sqlite3"),
            "TTH_LOG_FILE": str(tmp_path / "tth.log"),
            "OTEL_EXPORTER_OTLP_ENDPOINT": "false",
            **overrides,
        }
    )
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
