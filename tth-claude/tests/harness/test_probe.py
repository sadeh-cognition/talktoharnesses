"""Claude executable identity probing."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.harness import HarnessConfiguration

from tth_claude.harness.compatibility import load_claude_compatibility
from tth_claude.harness.probe import probe_claude

_FLOOR = load_claude_compatibility().floor


def _sdk() -> SimpleNamespace:
    class _Options:
        def __init__(self, **_kwargs: object) -> None:
            pass

    class _Client:
        def __init__(self, _options: object) -> None:
            pass

        async def __aenter__(self) -> _Client:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def get_server_info(self) -> dict[str, object]:
            return {
                "models": [
                    {
                        "value": "default",
                        "displayName": "Default (recommended)",
                        "description": "Opus 5.5 · Best for everyday, complex tasks",
                    },
                    {
                        "value": "sonnet",
                        "displayName": "Sonnet",
                        "description": "Sonnet 5.5 · Efficient for routine tasks",
                    },
                    {
                        "value": "claude-opus-4-8",
                        "displayName": "Opus 4.8",
                        "description": "Best for everyday, complex tasks",
                    },
                    {"value": "haiku", "displayName": "Haiku"},
                ]
            }

    return SimpleNamespace(
        __version__=_FLOOR.sdk_version,
        ClaudeAgentOptions=_Options,
        ClaudeSDKClient=_Client,
    )


@pytest.mark.asyncio
async def test_bundled_cli_probe_success_and_import_edges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tth_claude.harness import probe as probe_mod

    monkeypatch.setattr(
        probe_mod,
        "_import_claude_sdk",
        _sdk,
    )
    monkeypatch.setattr(probe_mod, "_bundled_cli_version", lambda: _FLOOR.version)
    caps, release = await probe_claude(
        HarnessConfiguration(
            kind=HarnessKind.CLAUDE,
            model="sonnet",
            working_directory="/tmp",
        )
    )
    assert release.cli_source == "bundled"
    assert caps.kind is HarnessKind.CLAUDE
    assert [(model.id, model.label) for model in caps.models] == [
        ("default", "Default (recommended) · Opus 5.5"),
        ("sonnet", "Sonnet 5.5"),
        ("claude-opus-4-8", "Opus 4.8"),
        ("haiku", "Haiku"),
    ]
    # bypassPermissions belongs to yolo and is not offered as a mode.
    assert [(mode.id, mode.label) for mode in caps.modes] == [
        ("default", "Default"),
        ("acceptEdits", "Accept edits"),
        ("plan", "Plan"),
    ]

    def _import_fail() -> object:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "claude-agent-sdk extra is not installed",
            details={"extra": "claude"},
        )

    monkeypatch.setattr(probe_mod, "_import_claude_sdk", _import_fail)
    with pytest.raises(DomainError) as missing:
        await probe_claude(HarnessConfiguration(kind=HarnessKind.CLAUDE, working_directory="/tmp"))
    assert missing.value.code is ErrorCode.PROVIDER_INCOMPATIBLE

    def _bundled_fail() -> str:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "unable to determine bundled Claude Code CLI version",
        )

    monkeypatch.setattr(
        probe_mod,
        "_import_claude_sdk",
        lambda: SimpleNamespace(__version__=_FLOOR.sdk_version),
    )
    monkeypatch.setattr(probe_mod, "_bundled_cli_version", _bundled_fail)
    with pytest.raises(DomainError):
        await probe_claude(HarnessConfiguration(kind=HarnessKind.CLAUDE, working_directory="/tmp"))

    monkeypatch.setattr(
        probe_mod,
        "_import_claude_sdk",
        lambda: SimpleNamespace(__version__=""),
    )
    with pytest.raises(DomainError) as no_ver:
        await probe_claude(HarnessConfiguration(kind=HarnessKind.CLAUDE, working_directory="/tmp"))
    assert no_ver.value.code is ErrorCode.PROVIDER_INCOMPATIBLE


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [None, "", "default"])
async def test_probe_takes_an_empty_mode_as_the_default(
    monkeypatch: pytest.MonkeyPatch, mode: str | None
) -> None:
    from tth_claude.harness import probe as probe_mod

    monkeypatch.setattr(probe_mod, "_import_claude_sdk", _sdk)
    monkeypatch.setattr(probe_mod, "_bundled_cli_version", lambda: _FLOOR.version)
    caps, _ = await probe_claude(
        HarnessConfiguration(kind=HarnessKind.CLAUDE, working_directory="/tmp", mode=mode)
    )
    assert caps.modes[0].id == "default"
