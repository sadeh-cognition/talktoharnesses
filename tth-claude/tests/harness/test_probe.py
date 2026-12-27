"""Claude executable identity probing."""

from __future__ import annotations

import asyncio
import errno
import io
import json
import sys
from types import SimpleNamespace
from typing import Any

import pytest
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.harness import HarnessConfiguration
from tth_types.public_messages import public_message

from tth_claude.harness.compatibility import load_claude_compatibility
from tth_claude.harness.probe import _discover_models, _import_claude_sdk, probe_claude

_FLOOR = load_claude_compatibility().floor


@pytest.fixture(autouse=True)
def _a_login_not_an_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)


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
                    # As a served catalog lists them: the alias described by
                    # the name of the listed model it resolves to.
                    {
                        "value": "best",
                        "resolvedModel": "claude-fable-5-2",
                        "displayName": "Best",
                        "description": "Fable 5.2",
                    },
                    {
                        "value": "claude-fable-5-2",
                        "resolvedModel": "claude-fable-5-2",
                        "displayName": "Fable 5.2",
                        "description": "For your toughest challenges",
                    },
                    # An alias of a model that is not listed keeps its label.
                    {
                        "value": "fable",
                        "resolvedModel": "claude-fable-5-1",
                        "displayName": "Fable 5.1",
                    },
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
    # A process whose CLI has already had time to read its account.
    monkeypatch.setattr(probe_mod, "_account_read_attempts", 0)
    caps, release = await probe_claude(
        HarnessConfiguration(
            kind=HarnessKind.CLAUDE,
            model="sonnet",
            working_directory="/tmp",
        )
    )
    assert release.cli_version == _FLOOR.version
    assert caps.kind is HarnessKind.CLAUDE
    assert [(model.id, model.label) for model in caps.models] == [
        ("default", "Default (recommended) · Opus 5.5"),
        ("sonnet", "Sonnet 5.5"),
        ("claude-opus-4-8", "Opus 4.8"),
        ("haiku", "Haiku"),
        ("best", "Best · Fable 5.2"),
        ("claude-fable-5-2", "Fable 5.2"),
        ("fable", "Fable 5.1"),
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

    monkeypatch.undo()
    monkeypatch.setitem(sys.modules, "claude_agent_sdk._cli_version", None)
    with pytest.raises(DomainError) as no_cli_version:
        probe_mod._bundled_cli_version()

    monkeypatch.setattr(
        probe_mod,
        "_import_claude_sdk",
        lambda: SimpleNamespace(__version__=""),
    )
    with pytest.raises(DomainError) as no_ver:
        await probe_claude(HarnessConfiguration(kind=HarnessKind.CLAUDE, working_directory="/tmp"))
    for unreadable in (no_cli_version, no_ver):
        assert public_message(unreadable.value.code, details=unreadable.value.details) == (
            "the installed Claude version could not be read; "
            "install a release that TalkToHarnesses supports"
        )


class _FreshHomeSdk:
    """A CLI in a home it has not run in before.

    Like the real one, it lists its account's models only after two sessions
    have each stayed open long enough (``reads_in`` seconds) to read something
    in the background: the first the login's account, the second that
    account's feature flags. Its first ``slow_sessions`` sessions read nothing
    however long they stay open, and with ``catalog`` off the account's flags
    leave the catalog off."""

    __version__ = _FLOOR.sdk_version

    def __init__(
        self,
        *,
        reads_in: float,
        failing_sessions: int = 0,
        slow_sessions: int = 0,
        catalog: bool = True,
    ) -> None:
        # How long each session stayed open after it listed its models.
        self.kept_running: list[float] = []
        self._reads = 0
        self._slow_sessions = slow_sessions
        self._failing_sessions = failing_sessions
        fake = self

        class _Client:
            def __init__(self, _options: object) -> None:
                self._listed_at = 0.0

            async def __aenter__(self) -> _Client:
                if fake._failing_sessions:
                    fake._failing_sessions -= 1
                    raise OSError("the CLI did not start")
                return self

            async def __aexit__(self, *_args: object) -> None:
                kept = asyncio.get_running_loop().time() - self._listed_at
                fake.kept_running.append(kept)
                if fake._slow_sessions:
                    fake._slow_sessions -= 1
                elif kept >= reads_in:
                    fake._reads += 1

            async def get_server_info(self) -> dict[str, object]:
                self._listed_at = asyncio.get_running_loop().time()
                served = [{"value": "claude-fable-5-2"}] if catalog and fake._reads >= 2 else []
                return {"models": [{"value": "default"}, *served]}

        self.ClaudeSDKClient = _Client

    def ClaudeAgentOptions(self, **_kwargs: object) -> object:  # noqa: N802
        return object()


_CONFIG = HarnessConfiguration(kind=HarnessKind.CLAUDE, working_directory="/tmp")
# The fake CLI reads within 20 ms; the probe keeps its sessions open for 50.
_READS_IN = 0.02


def _fresh_home(monkeypatch: pytest.MonkeyPatch, **cli: Any) -> tuple[Any, _FreshHomeSdk]:
    """The probe module in a new process, on a CLI in a home it has not run in."""
    from tth_claude.harness import probe as probe_mod

    sdk = _FreshHomeSdk(reads_in=_READS_IN, **cli)
    monkeypatch.setattr(probe_mod, "_import_claude_sdk", lambda: sdk)
    monkeypatch.setattr(probe_mod, "_bundled_cli_version", lambda: _FLOOR.version)
    monkeypatch.setattr(probe_mod, "_account_read_attempts", probe_mod._ACCOUNT_READ_ATTEMPTS)
    monkeypatch.setattr(probe_mod, "_account_read_lock", asyncio.Lock())
    monkeypatch.setattr(probe_mod, "_ACCOUNT_READ_SECONDS", 0.05)
    return probe_mod, sdk


async def _probed_models() -> list[str]:
    caps, _ = await probe_claude(_CONFIG)
    return [model.id for model in caps.models]


@pytest.mark.asyncio
async def test_the_first_probe_of_a_process_gives_the_cli_sessions_to_read_its_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, sdk = _fresh_home(monkeypatch, failing_sessions=1)

    # A probe whose sessions fail has given the CLI none: the next one still does.
    with pytest.raises(DomainError) as failed:
        await probe_claude(_CONFIG)
    assert failed.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert sdk.kept_running == []

    # Two sessions are kept open and their lists thrown away; the models come
    # from a third, which lists what those two let the CLI read.
    assert await _probed_models() == ["default", "claude-fable-5-2"]
    first, second, listing = sdk.kept_running
    assert min(first, second) >= _READS_IN > listing

    # Later probes are one short session each.
    assert await _probed_models() == ["default", "claude-fable-5-2"]
    assert len(sdk.kept_running) == 4 and sdk.kept_running[-1] < _READS_IN


@pytest.mark.asyncio
async def test_a_cli_that_read_too_slowly_gets_its_sessions_again_on_the_next_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The first session reads nothing in the time it is given, so the first
    # probe's three sessions end one read short of the catalog.
    probe_mod, sdk = _fresh_home(monkeypatch, slow_sessions=1)
    assert await _probed_models() == ["default"]
    assert len(sdk.kept_running) == 3

    # The next probe runs them again, and lists it.
    assert await _probed_models() == ["default", "claude-fable-5-2"]
    assert len(sdk.kept_running) == 6
    assert probe_mod._account_read_attempts == 0

    assert await _probed_models() == ["default", "claude-fable-5-2"]
    assert len(sdk.kept_running) == 7


@pytest.mark.asyncio
async def test_an_account_with_no_catalog_stops_paying_for_the_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe_mod, sdk = _fresh_home(monkeypatch, catalog=False)
    for probe in range(1, probe_mod._ACCOUNT_READ_ATTEMPTS + 1):
        assert await _probed_models() == ["default"]
        assert len(sdk.kept_running) == 3 * probe
    sessions = len(sdk.kept_running)

    assert await _probed_models() == ["default"]
    assert len(sdk.kept_running) == sessions + 1 and sdk.kept_running[-1] < _READS_IN


@pytest.mark.asyncio
async def test_probes_that_arrive_together_share_one_run_of_the_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, sdk = _fresh_home(monkeypatch)
    lists = await asyncio.gather(*(_probed_models() for _ in range(5)))
    assert lists == [["default", "claude-fable-5-2"]] * 5
    # Two sessions kept open, once, and a listing session for each probe.
    assert len(sdk.kept_running) == 7
    assert sum(kept >= _READS_IN for kept in sdk.kept_running) == 2

    # Nor do the probes that waited each use up one of the process's attempts
    # when the sessions they waited for listed no catalog.
    probe_mod, sdk = _fresh_home(monkeypatch, catalog=False)
    lists = await asyncio.gather(*(_probed_models() for _ in range(5)))
    assert lists == [["default"]] * 5
    assert len(sdk.kept_running) == 7
    assert probe_mod._account_read_attempts == probe_mod._ACCOUNT_READ_ATTEMPTS - 1


@pytest.mark.asyncio
async def test_an_api_key_lists_its_models_api_models_after_one_cli_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tth_claude.harness import probe as probe_mod

    monkeypatch.setattr(probe_mod, "_import_claude_sdk", _sdk)
    monkeypatch.setattr(probe_mod, "_bundled_cli_version", lambda: _FLOOR.version)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key-handle")
    seen: list[Any] = []

    def _urlopen(request: Any, timeout: float) -> io.BytesIO:
        seen.append(request)
        body = {
            "data": [
                # Named by the CLI: by id, and through an alias (``fable``).
                {"id": "claude-fable-5-2", "display_name": "Claude Fable 5.2"},
                {"id": "claude-fable-5-1", "display_name": "Claude Fable 5.1"},
                {"id": "claude-sonnet-5-5", "display_name": "Claude Sonnet 5.5"},
                {"id": "claude-x"},
                {"display_name": "no id"},
                "not a model",
            ]
        }
        return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setattr(probe_mod.urllib.request, "urlopen", _urlopen)
    caps, _ = await probe_claude(_CONFIG)
    cli_models = ["default", "sonnet", "claude-opus-4-8", "haiku", "best", "claude-fable-5-2"]
    assert [model.id for model in caps.models] == [
        *cli_models,
        "fable",
        "claude-sonnet-5-5",
        "claude-x",
    ]
    assert [model.label for model in caps.models[-2:]] == ["Sonnet 5.5", None]
    (request,) = seen
    assert request.full_url == "https://api.anthropic.com/v1/models?limit=1000"
    assert request.get_header("X-api-key") == "key-handle"

    # An API key has no organization, so no catalog to wait for: one short
    # session, and none of the process's attempts used.
    probe_mod, sdk = _fresh_home(monkeypatch)
    monkeypatch.setattr(probe_mod.urllib.request, "urlopen", _urlopen)
    assert (await _probed_models())[:2] == ["default", "claude-fable-5-2"]
    assert len(sdk.kept_running) == 1 and sdk.kept_running[0] < _READS_IN
    assert probe_mod._account_read_attempts == probe_mod._ACCOUNT_READ_ATTEMPTS

    # The Models API is best effort: when it cannot be read, the CLI's list stands.
    for unreadable in (_denied_request, _not_json, _not_a_model_list):
        monkeypatch.setattr(probe_mod.urllib.request, "urlopen", unreadable)
        assert await _probed_models() == ["default"]


def _denied_request(*_args: object, **_kwargs: object) -> object:
    raise OSError("egress denied")


def _not_json(*_args: object, **_kwargs: object) -> io.BytesIO:
    return io.BytesIO(b"not json")


def _not_a_model_list(*_args: object, **_kwargs: object) -> io.BytesIO:
    return io.BytesIO(b'{"data": "none"}')


def test_a_missing_sdk_is_explained(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", None)
    with pytest.raises(DomainError) as exc:
        _import_claude_sdk()
    assert public_message(exc.value.code, details=exc.value.details) == (
        "the SDK of the Claude harness is not installed where the harness runs; "
        "rebuild the harness's image or install the SDK there"
    )


@pytest.mark.parametrize(
    ("failure", "code", "expected"),
    [
        (
            RuntimeError("Control request timeout: initialize"),
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "the Claude CLI failed to list its models",
        ),
        (
            BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable"),
            ErrorCode.SANDBOX_UNAVAILABLE,
            "pids limit",
        ),
    ],
)
async def test_a_failed_discovery_is_explained(
    failure: Exception, code: ErrorCode, expected: str
) -> None:
    class Client:
        def __init__(self, _options: object) -> None: ...

        async def __aenter__(self) -> None:
            raise failure

        async def __aexit__(self, *_exc: object) -> None: ...

    sdk = SimpleNamespace(ClaudeAgentOptions=SimpleNamespace, ClaudeSDKClient=Client)
    with pytest.raises(DomainError) as exc:
        await _discover_models(sdk, "/tmp")
    assert exc.value.code is code
    assert expected in public_message(exc.value.code, details=exc.value.details)


@pytest.mark.asyncio
async def test_an_unsupported_platform_is_named_before_a_missing_sdk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", None)
    monkeypatch.setattr("tth_claude.harness.probe.sys.platform", "darwin")
    with pytest.raises(DomainError) as exc:
        await probe_claude(HarnessConfiguration(kind=HarnessKind.CLAUDE, working_directory="/tmp"))
    assert public_message(exc.value.code, details=exc.value.details) == (
        "Claude is not supported on darwin; supported platforms: linux, win32"
    )
