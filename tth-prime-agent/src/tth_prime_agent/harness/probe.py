"""Prime Agent version probe."""

from __future__ import annotations

import sys

from tth_types.enums import ErrorCode, HarnessSetting, IncompatibleReason
from tth_types.errors import DomainError, unsupported_setting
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
from tth_prime_agent.shared.cli_command import cli_version, run_cli
from tth_prime_agent.shared.compatibility import assert_supported_platform
from tth_prime_agent.shared.effort import validate_effort
from tth_prime_agent.shared.paths import resolve_kind_executable


async def probe_prime_agent(
    config: HarnessConfiguration,
) -> tuple[HarnessCapabilities, PrimeAgentReleaseRecord]:
    if config.mode is not None:
        # Thinking is the effort now.
        raise unsupported_setting(
            config.kind,
            HarnessSetting.MODE,
            config.mode,
            supported=(),
        )
    # Before looking for the CLI: installing it would not help on this platform.
    assert_supported_platform(
        sys.platform, load_prime_agent_compatibility().floor.platforms, harness_label="prime_agent"
    )
    executable = resolve_kind_executable(config.kind)
    release = match_release(await cli_version(executable, config.kind))
    output = await run_cli(
        executable,
        "model",
        "list",
        kind=config.kind,
        reason=IncompatibleReason.MODEL_DISCOVERY_FAILED,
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
            details={"reason": IncompatibleReason.MODEL_DISCOVERY_FAILED, "harness": "prime_agent"},
        )
    return tuple(models)
