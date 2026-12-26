"""Shared subprocess runner for provider model discovery commands."""

from __future__ import annotations

import asyncio
from pathlib import Path

from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError

from tth_prime_agent.shared.paths import naming_executable, resolve_directory


async def run_model_command(
    executable: Path,
    *args: str,
    kind: HarnessKind,
    working_directory: str,
) -> str:
    resolved_working_directory = resolve_directory(
        working_directory,
        error_code=ErrorCode.WORKING_DIRECTORY_NOT_FOUND,
    )
    with naming_executable(kind):
        process = await asyncio.create_subprocess_exec(
            str(executable),
            *args,
            cwd=resolved_working_directory,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    stdout, stderr = await process.communicate()
    if process.returncode not in (0, None):
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            f"{kind.value} model discovery failed",
            details={
                "reason": "model_discovery_failed",
                "harness": kind.value,
                "returncode": process.returncode,
                "stderr": stderr.decode("utf-8", errors="replace")[:500],
            },
        )
    # Some CLIs (prime-agent) print the model table to stderr when not attached to a TTY.
    output = stdout if stdout.strip() else stderr
    return output.decode("utf-8", errors="replace")
