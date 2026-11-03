"""Compatible identities for behavioral tests, derived from packaged data."""

from tth_types.harness import HarnessConfiguration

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


async def compatible_probe(config: HarnessConfiguration):
    del config
    release = compatible_release()
    return release.to_harness_capabilities(), release
