"""Claude executable identity probing."""

from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.harness import HarnessConfiguration, HarnessModelInfo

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
                        "resolvedModel": "claude-opus-5-5",
                        "displayName": "Default (recommended)",
                        "description": "Opus 5.5 · Best for everyday, complex tasks",
                    },
                    {
                        "value": "sonnet",
                        "resolvedModel": "claude-sonnet-5-5",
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
    # The account's models the CLI already names, by id or through an alias,
    # are not repeated; the others follow the CLI's own.
    monkeypatch.setattr(
        probe_mod,
        "_account_models",
        lambda: (
            HarnessModelInfo(id="claude-fable-5-2", label="Fable 5.2"),
            HarnessModelInfo(id="claude-opus-5-5", label="Opus 5.5"),
            HarnessModelInfo(id="claude-sonnet-5-5", label="Sonnet 5.5"),
            HarnessModelInfo(id="claude-opus-4-8", label="Opus 4.8"),
        ),
    )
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
        ("claude-fable-5-2", "Fable 5.2"),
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


def test_account_models_read_the_models_api_with_the_cli_login(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from tth_claude.harness import probe as probe_mod

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    # No login: nothing to ask with, and nothing is asked.
    monkeypatch.setattr(probe_mod.urllib.request, "urlopen", _unexpected_request)
    assert probe_mod._account_models() == ()

    (tmp_path / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "handle-token"}}), encoding="utf-8"
    )
    seen: list[Any] = []

    def _urlopen(request: Any, timeout: float) -> io.BytesIO:
        seen.append(request)
        body = {
            "data": [
                {"id": "claude-fable-5-2", "display_name": "Claude Fable 5.2"},
                {"id": "claude-x"},
                {"display_name": "no id"},
            ]
        }
        return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setattr(probe_mod.urllib.request, "urlopen", _urlopen)
    assert probe_mod._account_models() == (
        HarnessModelInfo(id="claude-fable-5-2", label="Fable 5.2"),
        HarnessModelInfo(id="claude-x", label=None),
    )
    (request,) = seen
    assert request.full_url == "https://api.anthropic.com/v1/models?limit=1000"
    assert request.get_header("Authorization") == "Bearer handle-token"
    assert request.get_header("Anthropic-beta") == "oauth-2025-04-20"

    # An API key is the CLI's credential when it is set.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key")
    assert probe_mod._models_api_headers() == {"x-api-key": "key"}


def test_account_models_failure_leaves_the_cli_list(monkeypatch: pytest.MonkeyPatch) -> None:
    from tth_claude.harness import probe as probe_mod

    monkeypatch.setenv("ANTHROPIC_API_KEY", "key")
    monkeypatch.setattr(probe_mod.urllib.request, "urlopen", _denied_request)
    assert probe_mod._account_models() == ()
    monkeypatch.setattr(probe_mod.urllib.request, "urlopen", _not_json)
    assert probe_mod._account_models() == ()


def _unexpected_request(*_args: object, **_kwargs: object) -> object:
    raise AssertionError("no request expected")


def _denied_request(*_args: object, **_kwargs: object) -> object:
    raise OSError("egress denied")


def _not_json(*_args: object, **_kwargs: object) -> io.BytesIO:
    return io.BytesIO(b"not json")
