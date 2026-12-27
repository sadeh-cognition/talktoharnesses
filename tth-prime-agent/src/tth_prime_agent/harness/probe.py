"""Prime Agent version probe."""

from __future__ import annotations

from tth_types.enums import ErrorCode, HarnessKind, HarnessSetting, IncompatibleReason
from tth_types.errors import DomainError, incompatible, require_offered
from tth_types.harness import (
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessModelInfo,
)
from tth_types.offered_settings import selected_mode, validate_effort

from tth_prime_agent.harness.compatibility import (
    PrimeAgentReleaseRecord,
    load_prime_agent_compatibility,
    match_release,
)
from tth_prime_agent.shared.cli_command import cli_version, locate_cli, run_cli


async def probe_prime_agent(
    config: HarnessConfiguration,
) -> tuple[HarnessCapabilities, PrimeAgentReleaseRecord]:
    # Thinking is the effort now.
    require_offered(config.kind, HarnessSetting.MODE, selected_mode(config.mode), ())
    executable = locate_cli(config.kind, load_prime_agent_compatibility().floor.platforms)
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
        raise incompatible(
            HarnessKind.PRIME_AGENT,
            IncompatibleReason.MODEL_DISCOVERY_FAILED,
            "Prime Agent advertised no models",
        )
    return tuple(models)
