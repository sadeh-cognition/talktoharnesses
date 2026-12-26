"""Grok --version probe with monkeypatched subprocess."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.harness import (
    HarnessCapabilities,
    HarnessConfiguration,
    LaunchSnapshot,
)
from tth_types.public_messages import public_message

from tests.fakes import _FakeAcpProcess
from tth_grok.harness import probe as probe_mod
from tth_grok.harness.compatibility import match_release


class _Proc:
    def __init__(self, stdout: bytes, returncode: int = 0) -> None:
        self.returncode = returncode
        self._stdout = stdout

    async def communicate(self) -> tuple[bytes, bytes]:
        return self._stdout, b"err"


def _fake_supervisor(
    process_factory: Callable[[], _FakeAcpProcess],
    *,
    version: str = "1.0.0 (3cd0d0cbce) [stable]",
) -> type[object]:
    class _Supervisor:
        def build_launch_snapshot(
            self, *, capabilities: HarnessCapabilities | None = None, **_kwargs: object
        ) -> LaunchSnapshot:
            caps = capabilities or HarnessCapabilities(kind=HarnessKind.GROK, version=version)
            return LaunchSnapshot(
                resolved_executable="/tmp/grok",
                harness_version=caps.version,
                working_directory="/tmp",
                adapter_version="grok-capability-probe",
                capabilities=caps,
            )

        async def spawn(self, _spec: object) -> _FakeAcpProcess:
            return process_factory()

    return _Supervisor


@pytest.mark.parametrize(
    "output",
    ("", "Available models:\nnot-a-row", "Available models:\n* bad model"),
)
def test_grok_model_list_rejects_malformed_output(output: str) -> None:
    with pytest.raises(DomainError) as exc:
        probe_mod._parse_models(output)
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE


def test_grok_model_list_accepts_1_0_3_output() -> None:
    models = probe_mod._parse_models(
        "Default model: grok-4.6\n\nAvailable models:\n  * grok-4.6 (default)\n  - grok-4.5\n"
    )

    assert [model.id for model in models] == ["grok-4.6", "grok-4.5"]


@pytest.mark.asyncio
async def test_probe_grok_success_and_error_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    executable = Path("/tmp/grok")

    def _resolve_kind(_kind: object) -> Path:
        return executable

    monkeypatch.setattr("tth_grok.shared.cli_command.resolve_kind_executable", _resolve_kind)

    async def ok_exec(*_a: object, **_k: object) -> _Proc:
        return _Proc(b"grok 1.0.1 (3cd0d0cbce)")

    async def models(*_a: object, **_k: object) -> str:
        return "Default model: grok-4.5\n\nAvailable models:\n  * grok-4.5 (default)\n"

    monkeypatch.setattr(asyncio, "create_subprocess_exec", ok_exec)
    monkeypatch.setattr(probe_mod, "run_cli", models)

    async def no_resume(*_args: object) -> probe_mod._InitializeProbe:
        return probe_mod._InitializeProbe(load_session=False)

    monkeypatch.setattr(probe_mod, "_probe_initialize", no_resume)
    caps, release = await probe_mod.probe_grok(
        HarnessConfiguration(
            kind=HarnessKind.GROK,
            working_directory="/tmp",
        )
    )
    assert release.cli_version == "1.0.1"
    assert caps.kind is HarnessKind.GROK
    assert [model.id for model in caps.models] == ["grok-4.5"]
    assert caps.supports_resume is False

    async def boom(*_a: object, **_k: object) -> _Proc:
        raise OSError("cannot exec")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", boom)
    with pytest.raises(DomainError) as os_exc:
        await probe_mod.probe_grok(
            HarnessConfiguration(
                kind=HarnessKind.GROK,
                working_directory="/tmp",
            )
        )
    assert os_exc.value.code is ErrorCode.INVALID_EXECUTABLE

    async def bad_rc(*_a: object, **_k: object) -> _Proc:
        return _Proc(b"", returncode=3)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", bad_rc)
    with pytest.raises(DomainError) as rc_exc:
        await probe_mod.probe_grok(
            HarnessConfiguration(
                kind=HarnessKind.GROK,
                working_directory="/tmp",
            )
        )
    assert rc_exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_methods", [(), ("cached_token",), ("grok.com",)])
async def test_grok_resume_probe_reads_initialize_capability(
    monkeypatch: pytest.MonkeyPatch,
    auth_methods: tuple[str, ...],
) -> None:
    """The probe only reads capabilities; credentials are checked lazily at
    session start, so advertised auth methods never make the probe fail."""
    process = _FakeAcpProcess(load_session=False, auth_methods=auth_methods)
    capabilities = HarnessCapabilities(
        kind=HarnessKind.GROK,
        version="1.0.0 (3cd0d0cbce) [stable]",
    )

    monkeypatch.setattr(probe_mod, "ProcessSupervisor", _fake_supervisor(lambda: process))
    probe = await probe_mod._probe_initialize(
        Path("/tmp/grok"),
        HarnessConfiguration(
            kind=HarnessKind.GROK,
            working_directory="/tmp",
        ),
        match_release("grok 1.0.0 (3cd0d0cbce)"),
        capabilities,
    )

    assert probe.load_session is False
    assert probe.models == {}
    assert probe.default_efforts is None
    methods = [request["method"] for request in process.requests]
    assert methods == ["initialize"]
    assert process.returncode == 0


@pytest.mark.asyncio
async def test_probe_grok_reads_per_model_efforts_and_labels_from_initialize(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Grok 1.0.98 advertises per-model reasoning efforts (including xhigh) in initialize._meta."""
    executable = Path("/tmp/grok")

    def _resolve_kind(_kind: object) -> Path:
        return executable

    monkeypatch.setattr("tth_grok.shared.cli_command.resolve_kind_executable", _resolve_kind)

    async def ok_exec(*_a: object, **_k: object) -> _Proc:
        return _Proc(b"grok 1.0.98 (11c359439e88) [stable]")

    async def models(*_a: object, **_k: object) -> str:
        return (
            "You are logged in with grok.com.\n\n"
            "Default model: grok-4.7\n\n"
            "Available models:\n"
            "  * grok-4.7 (default)\n"
            "  - grok-4.5\n"
            "  - grok-fast\n"
            "  - grok-legacy\n"
        )

    init_meta: dict[str, Any] = {
        "agentVersion": "1.0.98",
        "modelState": {
            "currentModelId": " grok-4.7 ",
            "availableModels": [
                {
                    "modelId": " grok-4.7 ",
                    "name": "Grok 4.7",
                    "_meta": {
                        "supportsReasoningEffort": True,
                        "reasoningEfforts": [
                            {"id": "xhigh", "value": "xhigh", "label": "Extra High"},
                            {"id": "high", "value": "high", "label": "High"},
                            {"id": "medium", "value": "medium", "label": "Medium"},
                            {"id": "low", "value": "low", "label": "Low"},
                        ],
                    },
                },
                {
                    "modelId": "grok-4.5",
                    "name": "Grok 4.5",
                    "_meta": {
                        "supportsReasoningEffort": True,
                        "reasoningEfforts": [
                            {"id": "high", "value": "high", "label": "High"},
                            {"id": "medium", "value": "medium", "label": "Medium"},
                            {"id": "low", "value": "low", "label": "Low"},
                        ],
                    },
                },
                {
                    "modelId": "grok-fast",
                    "name": "Grok Fast",
                    "_meta": {
                        "supportsReasoningEffort": False,
                        "reasoningEfforts": [{"id": "high", "label": "High"}],
                    },
                },
            ],
        },
    }

    spawned: list[_FakeAcpProcess] = []

    def make_process() -> _FakeAcpProcess:
        proc = _FakeAcpProcess(
            agent_version="1.0.98",
            load_session=True,
            init_meta=init_meta,
        )
        spawned.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", ok_exec)
    monkeypatch.setattr(probe_mod, "run_cli", models)
    monkeypatch.setattr(
        probe_mod,
        "ProcessSupervisor",
        _fake_supervisor(make_process, version="1.0.98 (11c359439e88) [stable]"),
    )

    caps, release = await probe_mod.probe_grok(
        HarnessConfiguration(
            kind=HarnessKind.GROK,
            working_directory="/tmp",
            model="grok-4.7",
            effort="xhigh",
        )
    )
    assert release.cli_version == "1.0.98"
    assert caps.supports_resume is True
    assert [e.id for e in caps.efforts] == ["xhigh", "high", "medium", "low"]
    by_id = {m.id: m for m in caps.models}
    assert by_id["grok-4.7"].label == "Grok 4.7"
    assert by_id["grok-4.7"].efforts is not None
    assert [e.id for e in by_id["grok-4.7"].efforts] == ["xhigh", "high", "medium", "low"]
    assert by_id["grok-4.5"].label == "Grok 4.5"
    assert by_id["grok-4.5"].efforts is not None
    assert [e.id for e in by_id["grok-4.5"].efforts] == ["high", "medium", "low"]
    # Explicit supportsReasoningEffort=False yields empty tuple, even if reasoningEfforts is set.
    assert by_id["grok-fast"].label == "Grok Fast"
    assert by_id["grok-fast"].efforts == ()
    # A model absent from initialize._meta.modelState keeps None (inherits provider efforts).
    assert by_id["grok-legacy"].label is None
    assert by_id["grok-legacy"].efforts is None
    assert spawned[-1].returncode == 0

    for rejected_model, rejected_effort in (("grok-4.5", "xhigh"), ("grok-fast", "low")):
        with pytest.raises(DomainError) as exc:
            await probe_mod.probe_grok(
                HarnessConfiguration(
                    kind=HarnessKind.GROK,
                    working_directory="/tmp",
                    model=rejected_model,
                    effort=rejected_effort,
                )
            )
        assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE


def test_parse_initialize_result_handles_effort_fallbacks_and_edge_cases() -> None:
    parsed = probe_mod._parse_initialize_result(
        {
            "agentCapabilities": {"loadSession": True},
            "_meta": {
                "modelState": {
                    "currentModelId": "unknown-model",
                    "availableModels": [
                        "not-a-dict",
                        {"modelId": "   ", "name": "Blank"},
                        {
                            "modelId": "grok-no-effort",
                            "_meta": {"supportsReasoningEffort": False},
                        },
                        {
                            "modelId": "grok-custom",
                            "name": "   ",
                            "_meta": {
                                "reasoningEfforts": [
                                    "not-a-dict",
                                    {"id": "   ", "value": "high", "label": "   "},
                                    {"id": 123, "value": "medium"},
                                    {"value": "high", "label": "Duplicate High"},
                                    {"id": "low", "label": "Low Effort"},
                                ]
                            },
                        },
                    ],
                }
            },
        }
    )

    assert parsed.load_session is True
    assert set(parsed.models) == {"grok-no-effort", "grok-custom"}
    assert parsed.models["grok-no-effort"].efforts == ()
    custom = parsed.models["grok-custom"]
    assert custom.label is None
    assert custom.efforts is not None
    assert [(e.id, e.label) for e in custom.efforts] == [
        ("high", "High"),
        ("medium", "Medium"),
        ("low", "Low Effort"),
    ]
    # Missing/unknown currentModelId falls back to the first model with non-empty efforts.
    assert parsed.default_efforts == custom.efforts


@pytest.mark.asyncio
async def test_an_unsupported_platform_is_named_before_a_missing_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TALKTOHARNESSES_GROK_EXECUTABLE", raising=False)
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr("tth_grok.shared.cli_command.sys.platform", "darwin")

    with pytest.raises(DomainError) as exc:
        await probe_mod.probe_grok(
            HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp")
        )

    assert public_message(exc.value.code, details=exc.value.details) == (
        "grok is not supported on darwin; supported platforms: linux"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("script", "expected"),
    [
        (
            "echo secret-output >&2; exit 3",
            "the grok CLI failed when asked for its version; "
            "check that it runs where the harness runs",
        ),
        (
            "echo secret-output; echo more",
            "the installed grok version could not be read; "
            "install a release that TalkToHarnesses supports",
        ),
    ],
)
async def test_a_cli_without_a_usable_version_is_explained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str, expected: str
) -> None:
    cli = tmp_path / "cli"
    cli.write_text(f"#!/bin/sh\n{script}\n")
    cli.chmod(0o755)
    monkeypatch.setenv("TALKTOHARNESSES_GROK_EXECUTABLE", str(cli))

    with pytest.raises(DomainError) as exc:
        await probe_mod.probe_grok(
            HarnessConfiguration(kind=HarnessKind.GROK, working_directory=str(tmp_path))
        )

    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert public_message(exc.value.code, details=exc.value.details) == expected
