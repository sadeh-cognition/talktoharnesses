"""Compatible identities for behavioral tests, derived from packaged data."""

from tth_types.harness import HarnessCapabilities, HarnessConfiguration, LaunchSnapshot

from tth_claude.harness.compatibility import (
    ClaudeReleaseRecord,
    load_claude_compatibility,
    match_release,
)


def compatible_release() -> ClaudeReleaseRecord:
    floor = load_claude_compatibility().floor
    return match_release(
        sdk_version=floor.sdk_version,
        cli_version=floor.version,
        cli_source="bundled",
        platform="linux",
    )


async def compatible_probe(
    config: HarnessConfiguration,
) -> tuple[HarnessCapabilities, ClaudeReleaseRecord]:
    del config
    release = compatible_release()
    return release.to_harness_capabilities(), release


def launch_snapshot() -> LaunchSnapshot:
    capabilities = compatible_release().to_harness_capabilities()
    return LaunchSnapshot(
        harness_version=capabilities.version,
        working_directory="/tmp",
        adapter_version=load_claude_compatibility().adapter_version,
        capabilities=capabilities,
    )
