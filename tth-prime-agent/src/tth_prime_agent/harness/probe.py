"""Prime Agent version probe."""

from __future__ import annotations

import asyncio
import sys

from tth_types.enums import ErrorCode
from tth_types.errors import DomainError
from tth_types.harness import (
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessModelInfo,
)

from tth_prime_agent.harness.compatibility import (
    PrimeAgentReleaseRecord,
    load_prime_agent_compatibility,
    match_release,
)
from tth_prime_agent.shared.compatibility import assert_supported_platform
from tth_prime_agent.shared.effort import validate_effort
from tth_prime_agent.shared.model_discovery import run_model_command
from tth_prime_agent.shared.paths import naming_executable, resolve_kind_executable


async def probe_prime_agent(
    config: HarnessConfiguration,
) -> tuple[HarnessCapabilities, PrimeAgentReleaseRecord]:
    if config.mode is not None:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "Prime Agent mode no longer represents thinking; recreate the harness with effort",
            details={"mode": config.mode},
        )
    # Before looking for the CLI: installing it would not help on this platform.
    assert_supported_platform(
        sys.platform, load_prime_agent_compatibility().floor.platforms, harness_label="prime_agent"
    )
    executable = resolve_kind_executable(config.kind)
    with naming_executable(config.kind):
        process = await asyncio.create_subprocess_exec(
            str(executable),
            "--version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    stdout, stderr = await process.communicate()
    if process.returncode not in (0, None):
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "prime-agent --version failed",
            details={
                "reason": "version_command_failed",
                "harness": config.kind.value,
                "returncode": process.returncode,
                "stderr": stderr.decode("utf-8", errors="replace")[:500],
            },
        )
    version_output = stdout if stdout.strip() else stderr
    release = match_release(version_output.decode("utf-8", errors="replace"))
    output = await run_model_command(
        executable,
        "model",
        "list",
        kind=config.kind,
        working_directory=config.working_directory,
    )
    models = _parse_models(output)
    capabilities = release.to_harness_capabilities().model_copy(update={"models": models})
    validate_effort(config, capabilities)
    return capabilities, release


def _parse_models(output: str) -> tuple[HarnessModelInfo, ...]:
    lines = [line for line in output.splitlines() if line.strip()]
    if not lines or lines[0].split()[:2] != ["provider", "model"]:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "malformed Prime Agent model list",
        )
    models: list[HarnessModelInfo] = []
    for line in lines[1:]:
        columns = line.split()
        if len(columns) != 6:
            raise DomainError(
                ErrorCode.PROVIDER_INCOMPATIBLE,
                "malformed Prime Agent model list",
            )
        provider, model_id = columns[:2]
        models.append(HarnessModelInfo(id=f"{provider}/{model_id}", label=model_id))
    if not models:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "Prime Agent advertised no models",
        )
    return tuple(models)
