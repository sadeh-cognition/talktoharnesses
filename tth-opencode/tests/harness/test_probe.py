"""OpenCode --version probe with monkeypatched subprocess."""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from tth_types.enums import ErrorCode, HarnessKind, IncompatibleReason
from tth_types.errors import DomainError
from tth_types.harness import HarnessCapabilities, HarnessConfiguration
from tth_types.public_messages import public_message

from tth_opencode.harness import probe as probe_mod


@pytest.fixture(autouse=True)
def _reset_probe_cache() -> Iterator[None]:
    probe_mod.reset_probe_cache_for_tests()
    yield
    probe_mod.reset_probe_cache_for_tests()


@pytest.fixture(autouse=True)
def catalog(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Where the probe looks for OpenCode's cached catalog: never the host's.

    The file is not written; a test that needs a catalog writes it.
    """
    monkeypatch.delenv("OPENCODE_MODELS_PATH", raising=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    path = tmp_path / "cache" / "opencode" / "models.json"
    path.parent.mkdir(parents=True)
    return path


class _Proc:
    def __init__(self, stdout: bytes, returncode: int = 0) -> None:
        self.returncode = returncode
        self._stdout = stdout

    async def communicate(self) -> tuple[bytes, bytes]:
        return self._stdout, b"err"


@pytest.mark.parametrize(
    "output", ("", "not-a-provider-model", "bad model/id", "/x\n{}\n", "x/\n{}\n")
)
def test_opencode_model_list_rejects_malformed_output(output: str) -> None:
    with pytest.raises(DomainError) as exc:
        probe_mod._parse_models(output)
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE


@pytest.mark.asyncio
async def test_probe_opencode_success_and_error_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    executable = Path("/tmp/opencode")

    def _resolve_kind(_kind: object) -> Path:
        return executable

    monkeypatch.setattr("tth_opencode.shared.cli_command.resolve_kind_executable", _resolve_kind)

    async def ok_exec(*_a: object, **_k: object) -> _Proc:
        return _Proc(b"1.2.27")

    async def run_cmd(_exe: object, *args: str, **_k: object) -> str:
        if args == ("agent", "list"):
            return _AGENT_LIST
        if args == ("debug", "config"):
            return "{}"
        return (
            'opencode/big-pickle\n{"name":"Big Pickle","variants":{"low":{},"high":{}}}\n'
            'lmstudio/openai/gpt-oss-20b\n{"name":"GPT OSS 20B"}\n'
        )

    monkeypatch.setattr(probe_mod.asyncio, "create_subprocess_exec", ok_exec)
    monkeypatch.setattr(probe_mod, "run_cli", run_cmd)
    caps, release, _rules = await probe_mod.probe_opencode(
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
    modes, _rules = probe_mod._parse_agents(_AGENT_LIST)
    assert [mode.id for mode in modes] == ["build", "plan", "reviewer"]


def test_agent_list_handles_trailing_whitespace_consistently() -> None:
    modes, rules = probe_mod._parse_agents("build (primary)   \t\r\n  []\n")
    assert [mode.id for mode in modes] == ["build"]
    assert list(rules) == ["build"]


def test_agent_list_carries_every_agents_rules() -> None:
    _modes, rules = probe_mod._parse_agents(_AGENT_LIST)

    assert list(rules) == [
        "build",
        "explore",
        "plan",
        "reviewer",
        "compaction",
        "summary",
        "title",
    ]
    assert [(rule.permission, rule.pattern, rule.action) for rule in rules["explore"]] == [
        ("*", "*", "deny")
    ]


@pytest.mark.parametrize(
    "output",
    [
        "",
        "   \n\t\n",
        "unexpected output\n",
        "build (primary)",
        "build (primary)\n",
        "build (primary)\nplan (primary)\n  []\n",
        'build (primary)\n  [{"a": 1}]\n',
        "build (primary)\n  []\nextra trailing text\n",
        "preamble\nbuild (primary)\n  []\n",
    ],
)
def test_an_agent_without_readable_rules_is_refused(output: str) -> None:
    with pytest.raises(DomainError) as exc:
        probe_mod._parse_agents(output)
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE


def _fake_cli(
    monkeypatch: pytest.MonkeyPatch, executable: Path, *, config: str = "{}"
) -> list[tuple[Path, tuple[str, ...], str]]:
    """Stub ``--version`` and route ``run_cli`` by subcommand."""
    calls: list[tuple[Path, tuple[str, ...], str]] = []

    def _resolve_kind(_kind: object) -> Path:
        return executable

    async def version_exec(*_a: object, **_k: object) -> _Proc:
        return _Proc(b"1.2.27")

    async def run(
        exe: Path,
        *args: str,
        kind: HarnessKind,
        reason: IncompatibleReason | None,
        working_directory: str,
    ) -> str:
        assert kind is HarnessKind.OPENCODE
        calls.append((exe, args, working_directory))
        if args == ("agent", "list"):
            return _AGENT_LIST
        if args == ("debug", "config"):
            return config
        return 'opencode/big-pickle\n{"name":"Big Pickle"}\n'

    monkeypatch.setattr("tth_opencode.shared.cli_command.resolve_kind_executable", _resolve_kind)
    monkeypatch.setattr(probe_mod.asyncio, "create_subprocess_exec", version_exec)
    monkeypatch.setattr(probe_mod, "run_cli", run)
    return calls


@pytest.mark.asyncio
async def test_probe_opencode_advertises_agent_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_cli(monkeypatch, Path("/tmp/opencode"))
    caps, _release, _rules = await probe_mod.probe_opencode(
        HarnessConfiguration(kind=HarnessKind.OPENCODE, working_directory="/tmp")
    )
    assert [mode.id for mode in caps.modes] == ["build", "plan", "reviewer"]
    assert (Path("/tmp/opencode"), ("agent", "list"), "/tmp") in calls


def _probe(working_directory: str = "/tmp") -> Any:
    return probe_mod.probe_opencode(
        HarnessConfiguration(kind=HarnessKind.OPENCODE, working_directory=working_directory)
    )


def _labels(caps: HarnessCapabilities) -> list[tuple[str, str | None]]:
    return [(item.id, item.label) for item in caps.providers]


@pytest.mark.asyncio
async def test_probe_names_each_model_provider_from_config_then_the_catalog(
    monkeypatch: pytest.MonkeyPatch, catalog: Path
) -> None:
    calls = _fake_cli(
        monkeypatch,
        Path("/tmp/opencode"),
        # Config names a provider only it defines and renames a catalog one.
        config='{"provider": {"lmstudio": {"name": "LM Studio"}, "opencode": {"name": "Zen"}}}',
    )

    async def run(
        exe: Path,
        *args: str,
        kind: HarnessKind,
        reason: IncompatibleReason | None,
        working_directory: str,
    ) -> str:
        if args[0] == "models":
            return (
                'opencode-go/glm-5.3\n{"providerID":"opencode-go","name":"GLM-5.3"}\n'
                'opencode/glm-5.3\n{"providerID":"opencode","name":"GLM-5.3"}\n'
                'opencode/big-pickle\n{"providerID":"opencode","name":"Big Pickle"}\n'
                'lmstudio/openai/gpt-oss-20b\n{"name":"GPT OSS 20B"}\n'
                'ollama/qwen3\n{"providerID":"ollama"}\n'
            )
        return await cli(exe, *args, kind=kind, reason=reason, working_directory=working_directory)

    cli = probe_mod.run_cli
    monkeypatch.setattr(probe_mod, "run_cli", run)
    catalog.write_text(
        '{"opencode": {"name": "OpenCode", "models": {}},'
        ' "opencode-go": {"name": "OpenCode Go", "models": {}}}'
    )
    caps, _release, _rules = await _probe()
    assert [(model.id, model.provider) for model in caps.models] == [
        ("opencode-go/glm-5.3", "opencode-go"),
        ("opencode/glm-5.3", "opencode"),
        ("opencode/big-pickle", "opencode"),
        ("lmstudio/openai/gpt-oss-20b", "lmstudio"),
        ("ollama/qwen3", "ollama"),
    ]
    # A provider neither config nor the catalog names keeps its id.
    assert _labels(caps) == [
        ("opencode-go", "OpenCode Go"),
        ("opencode", "Zen"),
        ("lmstudio", "LM Studio"),
        ("ollama", None),
    ]
    assert (Path("/tmp/opencode"), ("debug", "config"), "/tmp") in calls


@pytest.mark.asyncio
async def test_a_config_opencode_cannot_print_leaves_the_names_to_the_catalog(
    monkeypatch: pytest.MonkeyPatch, catalog: Path
) -> None:
    _fake_cli(monkeypatch, Path("/tmp/opencode"), config="not json")
    catalog.write_text('{"opencode": {"name": "OpenCode"}}')
    caps, _release, _rules = await _probe()
    assert _labels(caps) == [("opencode", "OpenCode")]


@pytest.mark.asyncio
async def test_opencode_models_path_replaces_the_cached_catalog(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, catalog: Path
) -> None:
    _fake_cli(monkeypatch, Path("/tmp/opencode"))
    catalog.write_text('{"opencode": {"name": "Cached OpenCode"}}')
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    # OpenCode runs in the working directory, so a relative path resolves there.
    (workspace / "pinned.json").write_text('{"opencode": {"name": "Pinned OpenCode"}}')
    monkeypatch.setenv("OPENCODE_MODELS_PATH", "pinned.json")
    caps, _release, _rules = await _probe(str(workspace))
    assert _labels(caps) == [("opencode", "Pinned OpenCode")]
    # An empty path is still set: OpenCode lists its bundled catalog, not the cache.
    monkeypatch.setenv("OPENCODE_MODELS_PATH", "")
    caps, _release, _rules = await _probe(str(workspace))
    assert _labels(caps) == [("opencode", None)]


@pytest.mark.asyncio
async def test_a_relative_cache_home_resolves_in_the_working_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _fake_cli(monkeypatch, Path("/tmp/opencode"))
    workspace = tmp_path / "workspace"
    (workspace / "cache" / "opencode").mkdir(parents=True)
    (workspace / "cache" / "opencode" / "models.json").write_text(
        '{"opencode": {"name": "OpenCode"}}'
    )
    monkeypatch.setenv("XDG_CACHE_HOME", "cache")
    caps, _release, _rules = await _probe(str(workspace))
    assert _labels(caps) == [("opencode", "OpenCode")]


@pytest.mark.asyncio
async def test_a_probe_without_a_home_names_providers_from_a_pinned_catalog(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _fake_cli(monkeypatch, Path("/tmp/opencode"))
    monkeypatch.delenv("XDG_CACHE_HOME")

    def no_home(path: str) -> str:
        return path

    monkeypatch.setattr(probe_mod.os.path, "expanduser", no_home)
    caps, _release, _rules = await _probe()
    assert _labels(caps) == [("opencode", None)]
    pinned = tmp_path / "pinned.json"
    pinned.write_text('{"opencode": {"name": "OpenCode"}}')
    monkeypatch.setenv("OPENCODE_MODELS_PATH", str(pinned))
    caps, _release, _rules = await _probe()
    assert _labels(caps) == [("opencode", "OpenCode")]


@pytest.mark.asyncio
async def test_the_catalog_is_parsed_again_only_when_it_changes(
    monkeypatch: pytest.MonkeyPatch, catalog: Path
) -> None:
    _fake_cli(monkeypatch, Path("/tmp/opencode"))
    catalog.write_text('{"opencode": {"name": "OpenCode"}}')
    caps, _release, _rules = await _probe()
    assert _labels(caps) == [("opencode", "OpenCode")]
    stat = catalog.stat()
    # Same size and mtime: the names parsed before stand.
    catalog.write_text('{"opencode": {"name": "OpenCodf"}}')
    os.utime(catalog, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    caps, _release, _rules = await _probe()
    assert _labels(caps) == [("opencode", "OpenCode")]
    os.utime(catalog, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    caps, _release, _rules = await _probe()
    assert _labels(caps) == [("opencode", "OpenCodf")]


@pytest.mark.asyncio
async def test_an_unreadable_catalog_keeps_the_names_last_parsed(
    monkeypatch: pytest.MonkeyPatch, catalog: Path
) -> None:
    _fake_cli(monkeypatch, Path("/tmp/opencode"))
    monkeypatch.setattr(probe_mod, "_CATALOG_RETRY_SECONDS", 0.0)
    catalog.write_text("{not json")
    caps, _release, _rules = await _probe()
    assert _labels(caps) == [("opencode", None)]
    catalog.write_text('{"opencode": {"name": "OpenCode"}}')
    caps, _release, _rules = await _probe()
    assert _labels(caps) == [("opencode", "OpenCode")]
    # As a running server rewriting it in place would leave it.
    catalog.write_text('{"opencode": {"na')
    caps, _release, _rules = await _probe()
    assert _labels(caps) == [("opencode", "OpenCode")]


@pytest.mark.asyncio
async def test_a_catalog_read_mid_rewrite_is_read_again(
    monkeypatch: pytest.MonkeyPatch, catalog: Path
) -> None:
    _fake_cli(monkeypatch, Path("/tmp/opencode"))
    catalog.write_text('{"opencode": {"na')

    def finish_the_write(_seconds: float) -> None:
        catalog.write_text('{"opencode": {"name": "OpenCode"}}')

    monkeypatch.setattr(probe_mod.time, "sleep", finish_the_write)
    caps, _release, _rules = await _probe()
    assert _labels(caps) == [("opencode", "OpenCode")]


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
async def test_every_probe_lists_the_agents_of_its_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Every probe runs the CLI, agents and config included; a session create
    goes on with the probe made just before it instead
    (``tests/test_probe_handoff.py``). Before 2026-11-17 the agents and config
    were kept for 60 s for every probe."""
    calls = _fake_cli(monkeypatch, Path("/tmp/opencode"))

    async def probe(working_directory: str) -> object:
        return await probe_mod.probe_opencode(
            HarnessConfiguration(kind=HarnessKind.OPENCODE, working_directory=working_directory)
        )

    def agent_lists() -> list[str]:
        return [cwd for _exe, args, cwd in calls if args == ("agent", "list")]

    await probe("/tmp")
    await probe("/tmp")
    await probe(str(tmp_path))
    assert agent_lists() == ["/tmp", "/tmp", str(tmp_path)]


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
    assert (exc.value.details["setting"], exc.value.details["value"]) == ("mode", mode)


@pytest.mark.parametrize(
    ("mode", "agent"), [(None, None), ("", None), ("default", None), ("plan", "plan")]
)
def test_opencode_agent_maps_default_modes_to_no_agent(mode: str | None, agent: str | None) -> None:
    assert probe_mod.opencode_agent(mode) == agent


@pytest.mark.asyncio
async def test_an_unsupported_platform_is_named_before_a_missing_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TALKTOHARNESSES_OPENCODE_EXECUTABLE", raising=False)
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr("tth_opencode.shared.cli_command.sys.platform", "darwin")

    with pytest.raises(DomainError) as exc:
        await probe_mod.probe_opencode(
            HarnessConfiguration(kind=HarnessKind.OPENCODE, working_directory="/tmp")
        )

    assert public_message(exc.value.code, details=exc.value.details) == (
        "OpenCode is not supported on darwin; supported platforms: linux, win32"
    )


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell script")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("script", "expected"),
    [
        (
            "echo secret-output >&2; exit 3",
            "the OpenCode CLI failed when asked for its version; "
            "check that it runs where the harness runs",
        ),
        (
            "echo secret-output; echo more",
            "the installed OpenCode version could not be read; "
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
    monkeypatch.setenv("TALKTOHARNESSES_OPENCODE_EXECUTABLE", str(cli))

    with pytest.raises(DomainError) as exc:
        await probe_mod.probe_opencode(
            HarnessConfiguration(kind=HarnessKind.OPENCODE, working_directory=str(tmp_path))
        )

    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert public_message(exc.value.code, details=exc.value.details) == expected


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in CLI is a shell script")
@pytest.mark.parametrize("exit_status", [1, 0])
async def test_a_failed_or_empty_agent_list_is_not_called_a_model_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_status: int
) -> None:
    cli = tmp_path / "cli"
    cli.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        "  --version) echo 1.2.27 ;;\n"
        '  models) echo opencode/big-pickle; echo \'{"name":"Big Pickle"}\' ;;\n'
        "  debug) echo '{}' ;;\n"
        f"  *) exit {exit_status} ;;\n"
        "esac\n"
    )
    cli.chmod(0o755)
    monkeypatch.setenv("TALKTOHARNESSES_OPENCODE_EXECUTABLE", str(cli))

    with pytest.raises(DomainError) as exc:
        await _probe(str(tmp_path))

    assert public_message(exc.value.code, details=exc.value.details) == (
        "the OpenCode CLI failed to list its agents; check its configuration and that "
        "it runs where the harness runs"
    )
