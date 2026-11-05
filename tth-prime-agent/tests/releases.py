"""Compatible identities for behavioral tests, derived from packaged data."""

from tth_types.harness import HarnessCapabilities, HarnessConfiguration, LaunchSnapshot

from tth_prime_agent.harness.compatibility import (
    PrimeAgentReleaseRecord,
    load_prime_agent_compatibility,
    match_release,
)


def compatible_release() -> PrimeAgentReleaseRecord:
    return match_release(load_prime_agent_compatibility().floor.version, platform="linux")


async def compatible_probe(
    config: HarnessConfiguration,
) -> tuple[HarnessCapabilities, PrimeAgentReleaseRecord]:
    del config
    release = compatible_release()
    return release.to_harness_capabilities(), release


def launch_snapshot() -> LaunchSnapshot:
    capabilities = compatible_release().to_harness_capabilities()
    return LaunchSnapshot(
        # Tests spawn fake processes; any existing executable stands in.
        resolved_executable="/bin/true",
        harness_version=capabilities.version,
        working_directory="/tmp",
        adapter_version=load_prime_agent_compatibility().adapter_version,
        capabilities=capabilities,
    )
