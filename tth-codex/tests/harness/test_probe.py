"""Codex probe identity matching."""

from __future__ import annotations

import sys
from types import SimpleNamespace
from typing import cast

import pytest
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.harness import HarnessConfiguration, HarnessServiceTierInfo
from tth_types.public_messages import public_message

from tests.releases import compatible_release
from tth_codex.harness import probe as probe_mod
from tth_codex.harness.compatibility import load_codex_compatibility

_FLOOR = load_codex_compatibility().floor


class _Config:
    def __init__(self, *, cwd: str) -> None:
        self.cwd = cwd


def _sdk_with_response(data: list[object]) -> SimpleNamespace:
    class _Client:
        def __init__(self, _config: object) -> None:
            pass

        async def __aenter__(self) -> _Client:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def models(self) -> SimpleNamespace:
            return SimpleNamespace(data=data)

    return SimpleNamespace(__version__=_FLOOR.sdk_version, AsyncCodex=_Client, CodexConfig=_Config)


def _model(
    model: str,
    *,
    display_name: str | None = None,
    efforts: tuple[str, ...] = (),
    is_default: bool = False,
    service_tiers: list[object] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        model=model,
        display_name=display_name,
        supported_reasoning_efforts=[
            SimpleNamespace(reasoning_effort=SimpleNamespace(value=effort)) for effort in efforts
        ],
        is_default=is_default,
        service_tiers=service_tiers,
    )


def _tier(tier_id: object, name: object = "Fast", description: object = "2x speed") -> object:
    return SimpleNamespace(id=tier_id, name=name, description=description)


@pytest.mark.asyncio
async def test_probe_matches_pinned_release(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        probe_mod,
        "_import_openai_codex",
        lambda: _sdk_with_response(
            [
                _model(
                    "gpt-5.6-sol",
                    display_name="GPT-5.6-Sol",
                    efforts=("low", "medium", "high"),
                    is_default=True,
                )
            ]
        ),
    )
    monkeypatch.setattr(probe_mod, "_runtime_version", lambda: _FLOOR.runtime_version)
    caps, release = await probe_mod.probe_codex(
        HarnessConfiguration(kind=HarnessKind.CODEX, working_directory="/tmp")
    )
    assert release.id == compatible_release().id
    assert caps.supports_resume is True
    assert [(model.id, model.label) for model in caps.models] == [("gpt-5.6-sol", "GPT-5.6-Sol")]
    assert [effort.id for effort in caps.efforts] == ["low", "medium", "high"]
    assert [(mode.id, mode.label) for mode in caps.modes] == [
        ("read_only", "Read only"),
        ("workspace_write", "Workspace write"),
        ("full_access", "Full access"),
    ]
    assert [effort.id for effort in caps.models[0].efforts or ()] == [
        "low",
        "medium",
        "high",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected"),
    (
        (None, ["read_only", "workspace_write", "full_access"]),
        ("", ["read_only", "workspace_write", "full_access"]),
        ("default", ["read_only", "workspace_write", "full_access"]),
        ("read_only", ["read_only", "workspace_write", "full_access"]),
        ("read-only", ["read-only", "workspace_write", "full_access"]),
        ("workspace-write", ["read_only", "workspace-write", "full_access"]),
        ("full-access", ["read_only", "workspace_write", "full-access"]),
    ),
)
async def test_probe_advertises_the_configured_mode_alias(
    monkeypatch: pytest.MonkeyPatch, mode: str | None, expected: list[str]
) -> None:
    """The proxy validates a switch target's mode against the advertised ids."""
    monkeypatch.setattr(
        probe_mod,
        "_import_openai_codex",
        lambda: _sdk_with_response([_model("gpt-5.6-sol", is_default=True)]),
    )
    monkeypatch.setattr(probe_mod, "_runtime_version", lambda: _FLOOR.runtime_version)
    caps, _release = await probe_mod.probe_codex(
        HarnessConfiguration(kind=HarnessKind.CODEX, working_directory="/tmp", mode=mode)
    )
    assert [info.id for info in caps.modes] == expected
    assert [info.label for info in caps.modes] == ["Read only", "Workspace write", "Full access"]


@pytest.mark.asyncio
async def test_probe_advertises_each_models_service_tiers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default model's tiers serve a harness configured with no model."""
    monkeypatch.setattr(
        probe_mod,
        "_import_openai_codex",
        lambda: _sdk_with_response(
            [
                _model("gpt-legacy"),
                _model(
                    "gpt-5.6-sol",
                    is_default=True,
                    service_tiers=[_tier("priority", "Fast", "1.5x speed, increased usage")],
                ),
            ]
        ),
    )
    monkeypatch.setattr(probe_mod, "_runtime_version", lambda: "0.169.0")
    caps, _release = await probe_mod.probe_codex(
        HarnessConfiguration(kind=HarnessKind.CODEX, working_directory="/tmp")
    )
    assert [(model.id, model.service_tiers) for model in caps.models] == [
        ("gpt-legacy", ()),
        (
            "gpt-5.6-sol",
            (
                HarnessServiceTierInfo(
                    id="priority", label="Fast", description="1.5x speed, increased usage"
                ),
            ),
        ),
    ]
    assert [tier.id for tier in caps.service_tiers] == ["priority"]


@pytest.mark.asyncio
async def test_codex_model_discovery_rejects_a_service_tier_list_that_is_not_a_list() -> None:
    sdk = _sdk_with_response([_model("gpt-5.6-sol", service_tiers=cast(list[object], "fast"))])
    with pytest.raises(DomainError) as exc:
        await probe_mod._discover_models(sdk, "/tmp")
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE


@pytest.mark.asyncio
@pytest.mark.parametrize("tier_id", (None, ""))
async def test_codex_model_discovery_skips_a_tier_without_an_id(tier_id: object) -> None:
    """One malformed optional tier must not fail the probe of every Codex harness."""
    sdk = _sdk_with_response(
        [_model("gpt-5.6-sol", service_tiers=[_tier(tier_id), _tier("priority", "Fast", "")])]
    )
    models, _default = await probe_mod._discover_models(sdk, "/tmp")
    assert models[0].service_tiers == (HarnessServiceTierInfo(id="priority", label="Fast"),)


@pytest.mark.asyncio
async def test_a_non_standard_catalog_default_tier_also_offers_standard() -> None:
    model = _model("gpt-5.6-sol", service_tiers=[_tier("priority", "Fast", "")])
    model.default_service_tier = "priority"
    plain = _model("gpt-plain", service_tiers=[_tier("priority", "Fast", "")])
    plain.default_service_tier = "default"
    models, _default = await probe_mod._discover_models(_sdk_with_response([model, plain]), "/tmp")
    assert models[0].default_service_tier == "priority"
    assert [tier.id for tier in models[0].service_tiers or ()] == ["default", "priority"]
    # A catalog default that is the standard tier changes nothing.
    assert models[1].default_service_tier is None
    assert [tier.id for tier in models[1].service_tiers or ()] == ["priority"]


@pytest.mark.parametrize(
    ("mode", "canonical"),
    (
        (None, "workspace_write"),
        ("", "workspace_write"),
        ("default", "workspace_write"),
        ("read-only", "read_only"),
        ("full_access", "full_access"),
        ("plan", None),
    ),
)
def test_canonical_codex_mode(mode: str | None, canonical: str | None) -> None:
    assert probe_mod.canonical_codex_mode(mode) == canonical


@pytest.mark.asyncio
@pytest.mark.parametrize("data", ([], [SimpleNamespace(model=None, display_name="bad")]))
async def test_codex_model_discovery_rejects_invalid_catalog(data: list[object]) -> None:
    with pytest.raises(DomainError) as exc:
        await probe_mod._discover_models(_sdk_with_response(data), "/tmp")
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE


@pytest.mark.asyncio
async def test_probe_missing_version_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        probe_mod,
        "_import_openai_codex",
        lambda: SimpleNamespace(__version__=""),
    )
    with pytest.raises(DomainError) as exc:
        await probe_mod.probe_codex(
            HarnessConfiguration(kind=HarnessKind.CODEX, working_directory="/tmp")
        )
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert exc.value.details["reason"] == "version_unreadable"


def test_runtime_version_falls_back_to_the_openai_codex_package(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib.metadata

    def version(name: str) -> str:
        if name == "openai-codex-cli-bin":
            raise importlib.metadata.PackageNotFoundError(name)
        assert name == "openai-codex"
        return _FLOOR.runtime_version

    monkeypatch.setattr(importlib.metadata, "version", version)
    assert probe_mod._runtime_version() == _FLOOR.runtime_version


def _sdk_failing_with(error: Exception) -> SimpleNamespace:
    class _FailingClient:
        def __init__(self, _config: object) -> None:
            pass

        async def __aenter__(self) -> _FailingClient:
            raise error

        async def __aexit__(self, *_args: object) -> None:
            return None

    return SimpleNamespace(
        __version__=_FLOOR.sdk_version, AsyncCodex=_FailingClient, CodexConfig=_Config
    )


@pytest.mark.asyncio
async def test_discovery_failure_is_a_runtime_start_failure_with_its_cause() -> None:
    sdk = _sdk_failing_with(RuntimeError("failed to initialize sqlite state runtime"))

    with pytest.raises(DomainError) as exc:
        await probe_mod._discover_models(sdk, "/tmp")

    assert exc.value.code is ErrorCode.RUNTIME_START_FAILED
    assert exc.value.message == (
        "Codex model discovery failed: RuntimeError: failed to initialize sqlite state runtime"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        BlockingIOError(11, "Resource temporarily unavailable"),
        RuntimeError("can't start new thread"),
        # The CLI's stderr, quoted by the SDK when the process exits.
        RuntimeError(
            "Codex process closed stdout. stderr_tail=Error: failed to open state DB at "
            "/home/agent/.codex/state_5.sqlite: error communicating with database: "
            "Resource temporarily unavailable (os error 11)"
        ),
    ],
    ids=["eagain", "python-thread", "cli-stderr"],
)
async def test_discovery_refused_a_process_names_the_sandbox_pids_limit(
    error: Exception,
) -> None:
    with pytest.raises(DomainError) as exc:
        await probe_mod._discover_models(_sdk_failing_with(error), "/tmp")

    assert exc.value.code is ErrorCode.SANDBOX_UNAVAILABLE
    assert exc.value.details == {"kind": "codex", "reason": "process_limit_reached"}
    assert "pids limit" in public_message(exc.value.code, details=exc.value.details)


def test_a_missing_sdk_is_explained(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "openai_codex", None)
    with pytest.raises(DomainError) as exc:
        probe_mod._import_openai_codex()
    assert public_message(exc.value.code, details=exc.value.details) == (
        "the SDK of the codex harness is not installed where the harness runs; "
        "rebuild the harness's image or install the SDK there"
    )


@pytest.mark.asyncio
async def test_an_unsupported_platform_is_named_before_a_missing_sdk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "openai_codex", None)
    monkeypatch.setattr("tth_codex.harness.probe.sys.platform", "darwin")
    with pytest.raises(DomainError) as exc:
        await probe_mod.probe_codex(
            HarnessConfiguration(kind=HarnessKind.CODEX, working_directory="/tmp")
        )
    assert public_message(exc.value.code, details=exc.value.details) == (
        "codex is not supported on darwin; supported platforms: linux, win32"
    )
