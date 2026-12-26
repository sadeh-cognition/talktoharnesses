"""Antigravity compatibility source tests."""

from __future__ import annotations

import pytest
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError, public_message

from tth_antigravity.harness.compatibility import (
    load_antigravity_compatibility,
    match_release,
    parse_version_stdout,
)


def test_load_and_match_release() -> None:
    doc = load_antigravity_compatibility()
    assert doc.floor.version == "1.4.12"
    release = match_release("1.4.12\n", platform="linux")
    assert release.id == "antigravity-1.4.12"
    assert release.agent_name == "Antigravity ACP Server"
    capabilities = release.to_harness_capabilities()
    assert capabilities.kind is HarnessKind.ANTIGRAVITY
    assert capabilities.supports_resume and capabilities.supports_interrupt
    assert capabilities.supports_multi_interaction and capabilities.supports_mcp_servers
    assert not capabilities.supports_steer
    # Newer releases above the floor are accepted.
    assert match_release("1.10.0", platform="linux").cli_version == "1.10.0"


def test_below_floor_fails() -> None:
    with pytest.raises(DomainError) as exc:
        match_release("1.4.11", platform="linux")
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert (
        public_message(exc.value.code, details=exc.value.details)
        == "antigravity version 1.4.11 is below the minimum supported version 1.4.12"
    )


@pytest.mark.parametrize("stdout", ["", "agy\n1.4.12", "unknown"])
def test_malformed_version_fails(stdout: str) -> None:
    with pytest.raises(DomainError):
        parse_version_stdout(stdout)


def test_version_may_carry_a_name() -> None:
    assert parse_version_stdout("agy 1.4.12") == "1.4.12"


def test_unsupported_platform_fails() -> None:
    with pytest.raises(DomainError) as exc:
        match_release("1.4.12", platform="win32")
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert (
        public_message(exc.value.code, details=exc.value.details)
        == "antigravity is not supported on win32; supported platforms: linux"
    )
