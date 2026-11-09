"""Compatible identities for behavioral tests, derived from packaged data."""

from tth_types.harness import HarnessCapabilities, HarnessConfiguration, LaunchSnapshot

from tth_codex.harness.compatibility import (
    CodexReleaseRecord,
    load_codex_compatibility,
    match_release,
)


def compatible_release() -> CodexReleaseRecord:
    floor = load_codex_compatibility().floor
    return match_release(
        sdk_version=floor.sdk_version, runtime_version=floor.runtime_version, platform="linux"
    )


async def compatible_probe(
    config: HarnessConfiguration,
) -> tuple[HarnessCapabilities, CodexReleaseRecord]:
    del config
    release = compatible_release()
    return release.to_harness_capabilities(), release


def launch_snapshot() -> LaunchSnapshot:
    capabilities = compatible_release().to_harness_capabilities()
    return LaunchSnapshot(
        harness_version=capabilities.version,
        working_directory="/tmp",
        adapter_version=load_codex_compatibility().adapter_version,
        capabilities=capabilities,
    )
