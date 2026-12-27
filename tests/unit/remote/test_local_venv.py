"""Unit tests for local_environment and local_venv helpers."""

from __future__ import annotations

import ast
import os
import sys
from pathlib import Path

import pytest
from tth_types.enums import HarnessKind
from tth_types.errors import DomainError

from talktoharnesses.remote import local_environment as environment_mod
from talktoharnesses.remote import local_venv as venv_mod
from talktoharnesses.remote.local_environment import find_bash, local_environment
from talktoharnesses.remote.local_splits import (
    LOCAL_PROGRAMS,
    LocalSplits,
    missing_program,
    sandbox_backend,
)

CLAUDE = HarnessKind.CLAUDE


@pytest.mark.parametrize(
    ("value", "expected"), [("", "docker"), ("docker", "docker"), (" None ", "none")]
)
def test_backend_defaults_to_docker(value: str, expected: str) -> None:
    assert sandbox_backend({"TTH_SANDBOX_BACKEND": value}) == expected
    assert sandbox_backend({}) == "docker"


def test_an_unknown_backend_is_refused() -> None:
    with pytest.raises(ValueError, match="TTH_SANDBOX_BACKEND"):
        sandbox_backend({"TTH_SANDBOX_BACKEND": "off"})


def test_the_proxys_virtual_environment_leaves_the_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    own = tmp_path / "venv" / ("Scripts" if sys.platform == "win32" else "bin")
    monkeypatch.setattr(environment_mod.sys, "prefix", str(tmp_path / "venv"))
    path = os.pathsep.join((str(own), str(tmp_path)))

    assert local_environment({"PATH": path, "EMPTY": ""}, ("EMPTY",)) == {"PATH": str(tmp_path)}


def test_windows_never_picks_the_bash_on_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``bash.exe`` on a Windows ``PATH`` is WSL's; Git's sits beside git."""
    git = tmp_path / "Git" / "cmd" / "git.exe"
    bash = tmp_path / "Git" / "bin" / "bash.exe"
    for path in (git, bash):
        path.parent.mkdir(parents=True)
        path.touch()

    found: dict[str, str] = {
        "git": str(git),
        "bash": "C:/Windows/System32/bash.exe",
    }

    def which(name: str, path: str | None = None) -> str | None:
        del path
        return found.get(name)

    monkeypatch.setattr(environment_mod.sys, "platform", "win32")
    monkeypatch.setattr(environment_mod.shutil, "which", which)

    assert find_bash({}) == str(bash)


def test_the_programs_are_the_ones_each_split_resolves() -> None:
    """A split's own table is the one it runs by; the host only reports it."""
    root = Path(__file__).resolve().parents[3]
    found: dict[str, tuple[str, str]] = {}
    for kind in HarnessKind:
        package = f"tth_{kind.value}"
        source = root / package.replace("_", "-") / "src" / package / "shared" / "paths.py"
        if not source.exists():
            continue  # The kind brings its own program.
        for node in ast.parse(source.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.AnnAssign) and isinstance(node.value, ast.Dict):
                for key, value in zip(node.value.keys, node.value.values, strict=True):
                    assert isinstance(key, ast.Attribute)
                    found[key.attr] = ast.literal_eval(value)
    assert found == {kind.name: program for kind, program in LOCAL_PROGRAMS.items()}


def test_a_missing_program_is_named(tmp_path: Path) -> None:
    environ = {"PATH": str(tmp_path)}
    assert missing_program(CLAUDE, environ) is None, "it brings its own"
    assert missing_program(HarnessKind.OPENCODE, environ) == "opencode"
    program = tmp_path / ("opencode.exe" if sys.platform == "win32" else "opencode")
    program.write_text("")
    program.chmod(0o755)
    assert missing_program(HarnessKind.OPENCODE, environ) is None
    elsewhere = {"TALKTOHARNESSES_OPENCODE_EXECUTABLE": str(tmp_path / "none")}
    assert missing_program(HarnessKind.OPENCODE, environ | elsewhere) == str(tmp_path / "none")


def test_a_login_runs_the_splits_own_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installed: list[HarnessKind] = []

    def fake_install(kind: HarnessKind, **_: object) -> None:
        installed.append(kind)

    monkeypatch.setattr(venv_mod, "install_split", fake_install)

    base_env = {"PATH": os.environ.get("PATH", ""), "ANTHROPIC_API_KEY": "sk-claude"}
    command, environment = venv_mod.login_command(
        CLAUDE, environ=base_env | {"SECRET": "x"}, state_dir=tmp_path
    )

    assert installed == [CLAUDE]
    assert command[1:] == ["-m", "tth_claude.login"]
    assert "SECRET" not in environment
    assert not hasattr(LocalSplits, "login_command")
    with pytest.raises(DomainError, match="model providers"):
        venv_mod.login_command(HarnessKind.HARNESS, environ=base_env, state_dir=tmp_path)


def test_windows_case_insensitive_env_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Stub shutil.which because patching sys.platform="win32" on POSIX causes
    # stdlib shutil.which to import Windows-only _winapi.
    seen_paths: list[str | None] = []

    def fake_which(cmd: str, path: str | None = None) -> str | None:
        seen_paths.append(path)
        if not path:
            return None
        for entry in path.split(os.pathsep):
            candidate = Path(entry) / cmd
            if candidate.is_file():
                return str(candidate)
        return None

    monkeypatch.setattr(environment_mod.shutil, "which", fake_which)
    monkeypatch.setattr(venv_mod.shutil, "which", fake_which)
    monkeypatch.setattr(environment_mod.sys, "platform", "win32")
    monkeypatch.setattr(venv_mod.sys, "platform", "win32")

    git_bash = tmp_path / "ProgramFiles" / "Git" / "bin" / "bash.exe"
    git_bash.parent.mkdir(parents=True)
    git_bash.touch()
    assert find_bash({"ProgramFiles": str(tmp_path / "ProgramFiles")}) == str(git_bash)

    cli_dir = tmp_path / "cli"
    cli_dir.mkdir()
    opencode = cli_dir / "opencode"
    opencode.touch()
    opencode.chmod(0o755)
    assert missing_program(HarnessKind.OPENCODE, {"Path": str(cli_dir)}) is None
    assert str(cli_dir) in seen_paths
    assert (
        missing_program(
            HarnessKind.OPENCODE,
            {"talktoharnesses_opencode_executable": str(opencode)},
        )
        is None
    )

    env = local_environment(
        {"tth_local_env": "my_var", "My_Var": "val", "Path": str(cli_dir)},
        ("OTHER_KEY",),
    )
    assert env["My_Var"] == "val"
