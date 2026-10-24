"""OpenCode --version probe with monkeypatched subprocess."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.harness import HarnessConfiguration

from tth_opencode.harness import probe as probe_mod


@pytest.fixture(autouse=True)
def _reset_probe_cache() -> Iterator[None]:
    probe_mod.reset_probe_cache_for_tests()
    yield
    probe_mod.reset_probe_cache_for_tests()


class _Proc:
    def __init__(self, stdout: bytes, returncode: int = 0) -> None:
        self.returncode = returncode
        self._stdout = stdout

    async def communicate(self) -> tuple[bytes, bytes]:
        return self._stdout, b"err"


@pytest.mark.parametrize("output", ("", "not-a-provider-model", "bad model/id"))
def test_opencode_model_list_rejects_malformed_output(output: str) -> None:
    with pytest.raises(DomainError) as exc:
        probe_mod._parse_models(output)
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE


@pytest.mark.asyncio
async def test_probe_opencode_success_and_error_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    executable = Path("/tmp/opencode")

    def _resolve_kind(_kind: object) -> Path:
        return executable

    monkeypatch.setattr(probe_mod, "resolve_kind_executable", _resolve_kind)

    async def ok_exec(*_a: object, **_k: object) -> _Proc:
        return _Proc(b"1.2.27")

    async def models(*_a: object, **_k: object) -> str:
        return (
            'opencode/big-pickle\n{"name":"Big Pickle","variants":{"low":{},"high":{}}}\n'
            'lmstudio/openai/gpt-oss-20b\n{"name":"GPT OSS 20B"}\n'
        )

    monkeypatch.setattr(probe_mod.asyncio, "create_subprocess_exec", ok_exec)
    monkeypatch.setattr(probe_mod, "run_model_command", models)
    caps, release = await probe_mod.probe_opencode(
        HarnessConfiguration(
            kind=HarnessKind.OPENCODE,
            model="configured/typo",
            working_directory="/tmp",
        )
    )
    assert release.cli_version == "1.2.27"
    assert caps.kind is HarnessKind.OPENCODE
    assert [model.id for model in caps.models] == [
        "opencode/big-pickle",
        "lmstudio/openai/gpt-oss-20b",
    ]
    assert [effort.id for effort in caps.models[0].efforts or ()] == ["low", "high"]
    assert caps.models[1].efforts == ()

    async def boom(*_a: object, **_k: object) -> _Proc:
        raise OSError("cannot exec")

    monkeypatch.setattr(probe_mod.asyncio, "create_subprocess_exec", boom)
    with pytest.raises(DomainError) as os_exc:
        await probe_mod.probe_opencode(
            HarnessConfiguration(
                kind=HarnessKind.OPENCODE,
                working_directory="/tmp",
            )
        )
    assert os_exc.value.code is ErrorCode.INVALID_EXECUTABLE

    async def bad_rc(*_a: object, **_k: object) -> _Proc:
        return _Proc(b"", returncode=1)

    monkeypatch.setattr(probe_mod.asyncio, "create_subprocess_exec", bad_rc)
    with pytest.raises(DomainError) as rc_exc:
        await probe_mod.probe_opencode(
            HarnessConfiguration(
                kind=HarnessKind.OPENCODE,
                working_directory="/tmp",
            )
        )
    assert rc_exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE


# Abridged ``opencode agent list`` output from opencode 1.18.30.
_AGENT_LIST = """build (primary)
  [
  {
    "permission": "*",
    "action": "allow",
    "pattern": "*"
  }
]
explore (subagent)
  [
  {
    "permission": "*",
    "action": "deny",
    "pattern": "*"
  }
]
plan (primary)
  []
reviewer (all)
  []
compaction (primary)
  []
summary (primary)
  []
title (primary)
  []
"""


def test_agent_list_advertises_selectable_primary_agents_only() -> None:
    modes = probe_mod._parse_agent_modes(_AGENT_LIST)
    assert [mode.id for mode in modes] == ["build", "plan", "reviewer"]
    assert probe_mod._parse_agent_modes("") == ()


def _fake_cli(
    monkeypatch: pytest.MonkeyPatch, executable: Path
) -> list[tuple[Path, tuple[str, ...], str]]:
    """Stub ``--version`` and route ``run_model_command`` by subcommand."""
    calls: list[tuple[Path, tuple[str, ...], str]] = []

    def _resolve_kind(_kind: object) -> Path:
        return executable

    async def version_exec(*_a: object, **_k: object) -> _Proc:
        return _Proc(b"1.2.27")

    async def run(exe: Path, *args: str, provider: str, working_directory: str) -> str:
        assert provider == "OpenCode"
        calls.append((exe, args, working_directory))
        if args == ("agent", "list"):
            return _AGENT_LIST
        return 'opencode/big-pickle\n{"name":"Big Pickle"}\n'

    monkeypatch.setattr(probe_mod, "resolve_kind_executable", _resolve_kind)
    monkeypatch.setattr(probe_mod.asyncio, "create_subprocess_exec", version_exec)
    monkeypatch.setattr(probe_mod, "run_model_command", run)
    return calls


@pytest.mark.asyncio
async def test_probe_opencode_advertises_agent_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_cli(monkeypatch, Path("/tmp/opencode"))
    caps, _release = await probe_mod.probe_opencode(
        HarnessConfiguration(kind=HarnessKind.OPENCODE, working_directory="/tmp")
    )
    assert [mode.id for mode in caps.modes] == ["build", "plan", "reviewer"]
    assert calls[-1] == (Path("/tmp/opencode"), ("agent", "list"), "/tmp")


@pytest.mark.asyncio
async def test_probe_lists_models_from_a_refreshed_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_cli(monkeypatch, Path("/tmp/opencode"))
    await probe_mod.probe_opencode(
        HarnessConfiguration(kind=HarnessKind.OPENCODE, working_directory="/tmp")
    )
    assert calls[0] == (Path("/tmp/opencode"), ("models", "--verbose", "--refresh"), "/tmp")


@pytest.mark.asyncio
async def test_agent_list_is_cached_per_executable_build_and_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    executable = tmp_path / "opencode"
    executable.write_text("v1")
    calls = _fake_cli(monkeypatch, executable)

    async def probe(working_directory: str) -> None:
        await probe_mod.probe_opencode(
            HarnessConfiguration(kind=HarnessKind.OPENCODE, working_directory=working_directory)
        )

    def agent_lists() -> list[str]:
        return [cwd for _exe, args, cwd in calls if args == ("agent", "list")]

    await probe("/tmp")
    await probe("/tmp")
    assert agent_lists() == ["/tmp"]
    await probe(str(tmp_path))
    assert agent_lists() == ["/tmp", str(tmp_path)]
    # A rebuilt executable (new size/mtime) invalidates the cached agents.
    executable.write_text("v2 build")
    await probe("/tmp")
    assert agent_lists() == ["/tmp", str(tmp_path), "/tmp"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [None, "", "default", "plan", "reviewer"])
async def test_probe_accepts_default_and_advertised_modes(
    monkeypatch: pytest.MonkeyPatch, mode: str | None
) -> None:
    _fake_cli(monkeypatch, Path("/tmp/opencode"))
    await probe_mod.probe_opencode(
        HarnessConfiguration(kind=HarnessKind.OPENCODE, working_directory="/tmp", mode=mode)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["explore", "compaction", "missing"])
async def test_probe_rejects_a_mode_that_is_not_a_selectable_agent(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    _fake_cli(monkeypatch, Path("/tmp/opencode"))
    with pytest.raises(DomainError) as exc:
        await probe_mod.probe_opencode(
            HarnessConfiguration(kind=HarnessKind.OPENCODE, working_directory="/tmp", mode=mode)
        )
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert exc.value.details == {"mode": mode}


@pytest.mark.parametrize(
    ("mode", "agent"), [(None, None), ("", None), ("default", None), ("plan", "plan")]
)
def test_opencode_agent_maps_default_modes_to_no_agent(mode: str | None, agent: str | None) -> None:
    assert probe_mod.opencode_agent(mode) == agent
