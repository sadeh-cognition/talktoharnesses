"""Codex compatibility source tests."""

from __future__ import annotations

import pytest
from tth_types.errors import DomainError
from tth_types.public_messages import public_message

from tth_codex.harness.compatibility import (
    load_codex_compatibility,
    match_release,
)


def test_load_and_match_release() -> None:
    doc = load_codex_compatibility()
    assert doc.adapter_version == "2026.8.5"
    assert doc.floor.version == "0.169.0"
    release = match_release(sdk_version="0.169.0", runtime_version="0.169.0", platform="linux")
    assert release.id == "codex-openai-codex-0.169.0"
    assert release.capabilities.supports_steer is True


@pytest.mark.parametrize(
    ("sdk_version", "runtime_version", "package"),
    [("9.9.9", "9.9.9", "openai-codex"), ("0.169.0", "9.9.9", "openai-codex-cli-bin")],
)
def test_another_version_names_the_package_and_the_required_one(
    sdk_version: str, runtime_version: str, package: str
) -> None:
    with pytest.raises(DomainError) as exc:
        match_release(sdk_version=sdk_version, runtime_version=runtime_version, platform="linux")
    assert public_message(exc.value.code, details=exc.value.details) == (
        f"{package} 9.9.9 is installed where the harness runs, but 0.169.0 is required; "
        "rebuild the harness's image or install that version there"
    )
