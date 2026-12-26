"""Claude compatibility source tests."""

from __future__ import annotations

import pytest
from tth_types.enums import ErrorCode
from tth_types.errors import DomainError
from tth_types.public_messages import public_message

from tth_claude.harness.compatibility import (
    load_claude_compatibility,
    match_release,
)


def test_load_and_match_release() -> None:
    doc = load_claude_compatibility()
    assert doc.adapter_version == "2026.8.5"
    release = match_release(
        sdk_version="0.2.176",
        cli_version="2.1.316",
        cli_source="bundled",
        platform="linux",
    )
    assert release.id == "claude-agent-sdk-0.2.176-bundled-2.1.316"
    assert release.capabilities.supports_steer is True


def test_newer_cli_above_floor_is_accepted() -> None:
    release = match_release(
        sdk_version="0.2.176",
        cli_version="2.1.320",
        cli_source="explicit",
        platform="linux",
    )
    assert release.cli_version == "2.1.320"


def test_unknown_sdk_fails() -> None:
    with pytest.raises(DomainError) as exc:
        match_release(sdk_version="0.0.1", cli_version="2.1.316", platform="linux")
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert public_message(exc.value.code, details=exc.value.details) == (
        "claude-agent-sdk 0.0.1 is installed where the harness runs, but 0.2.176 is required; "
        "rebuild the harness's image or install that version there"
    )


@pytest.mark.parametrize("cli_version", ["2.1.0", "2.1.88", "2.1.315"])
def test_cli_below_floor_fails(cli_version: str) -> None:
    """Below CLI 2.1.316 the model may ignore the queued message a steer is."""
    with pytest.raises(DomainError) as exc:
        match_release(sdk_version="0.2.176", cli_version=cli_version, cli_source="explicit")
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
