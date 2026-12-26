"""Claude compatibility source tests."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
from claude_agent_sdk._cli_version import __cli_version__
from tth_types.enums import ErrorCode
from tth_types.errors import DomainError

from tth_claude.harness.compatibility import (
    load_claude_compatibility,
    match_release,
)

_FLOOR = load_claude_compatibility().floor


def test_the_floor_names_the_pinned_sdk_and_its_cli() -> None:
    """The probe accepts the floor's SDK version alone and runs the CLI that SDK
    bundles, so the pin and both halves of the floor move together."""
    pyproject = Path(__file__).parents[2] / "pyproject.toml"
    dependencies = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["dependencies"]
    assert f"claude-agent-sdk=={_FLOOR.sdk_version}" in dependencies
    assert __cli_version__ == _FLOOR.version


def test_load_and_match_release() -> None:
    doc = load_claude_compatibility()
    assert doc.adapter_version == "2026.8.5"
    release = match_release(
        sdk_version=_FLOOR.sdk_version,
        cli_version=_FLOOR.version,
        platform="linux",
    )
    assert release.id == f"claude-agent-sdk-{_FLOOR.sdk_version}-bundled-{_FLOOR.version}"
    assert release.capabilities.supports_steer is True


def test_newer_cli_above_floor_is_accepted() -> None:
    release = match_release(
        sdk_version=_FLOOR.sdk_version,
        cli_version="2.1.9999",
        platform="linux",
    )
    assert release.cli_version == "2.1.9999"


def test_unknown_sdk_fails() -> None:
    with pytest.raises(DomainError) as exc:
        match_release(sdk_version="0.0.1", cli_version=_FLOOR.version)
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE


@pytest.mark.parametrize("cli_version", ["2.1.0", "2.1.88", "2.1.316"])
def test_cli_below_floor_fails(cli_version: str) -> None:
    with pytest.raises(DomainError) as exc:
        match_release(sdk_version=_FLOOR.sdk_version, cli_version=cli_version)
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
