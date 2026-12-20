"""The credential table installers read from the proxy image."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from tth_types.enums import HarnessKind

from talktoharnesses.remote.credential_table import credential_table
from talktoharnesses.remote.sandbox_auth import AUTH_FILE_DEFAULTS

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_one_line_per_kind_with_its_login_and_api_keys() -> None:
    lines = credential_table()

    assert len(lines) == len(AUTH_FILE_DEFAULTS) and lines == sorted(lines)
    assert all(not line.startswith(f"{HarnessKind.HARNESS.value}|") for line in lines)
    assert (
        "claude|TTH_SANDBOX_CLAUDE_AUTH_FILE|.claude/.credentials.json|ANTHROPIC_API_KEY" in lines
    )
    # Image slugs, and a kind without API key variables keeps the empty field.
    assert "prime-agent|TTH_SANDBOX_PRIME_AGENT_AUTH_FILE|.prime/agent/auth.json|" in lines


def test_the_module_runs_without_django_settings() -> None:
    environment = {
        key: value for key, value in os.environ.items() if key != "DJANGO_SETTINGS_MODULE"
    }

    result = subprocess.run(
        [sys.executable, "-m", "talktoharnesses.remote.credential_table"],
        cwd=REPO_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == credential_table()
