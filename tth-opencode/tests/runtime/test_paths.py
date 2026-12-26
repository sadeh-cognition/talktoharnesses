"""Path resolution and ownership security checks."""

from __future__ import annotations

import errno
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import ValidationError
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.public_messages import public_message

from tth_opencode.shared import paths as paths_mod
from tth_opencode.shared.directories import effective_access, resolve_directory
from tth_opencode.shared.paths import (
    naming_executable,
    resolve_executable,
    resolve_kind_executable,
    resolve_launch_paths,
)


def test_resolve_directory_missing(tmp_path: Path) -> None:
    missing = tmp_path / "nope"
    with pytest.raises(DomainError) as ei:
        resolve_directory(str(missing), error_code=ErrorCode.WORKING_DIRECTORY_NOT_FOUND)
    assert ei.value.code is ErrorCode.WORKING_DIRECTORY_NOT_FOUND


def test_resolve_directory_file_not_dir(tmp_path: Path) -> None:
    f = tmp_path / "file"
    f.write_text("x")
    with pytest.raises(DomainError) as ei:
        resolve_directory(str(f), error_code=ErrorCode.WORKSPACE_ROOT_NOT_FOUND)
    assert ei.value.code is ErrorCode.WORKSPACE_ROOT_NOT_FOUND


@pytest.mark.skipif(sys.platform == "win32", reason="symbolic links need a privilege")
def test_resolve_directory_symlink(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    resolved = resolve_directory(str(link), error_code=ErrorCode.WORKING_DIRECTORY_NOT_FOUND)
    assert resolved == real.resolve()


def test_resolve_directory_does_not_create(tmp_path: Path) -> None:
    missing = tmp_path / "a" / "b"
    with pytest.raises(DomainError):
        resolve_directory(str(missing), error_code=ErrorCode.WORKING_DIRECTORY_NOT_FOUND)
    assert not missing.exists()


def test_invalid_executable_missing(tmp_path: Path) -> None:
    with pytest.raises(DomainError) as ei:
        resolve_executable(str(tmp_path / "missing-bin"))
    assert ei.value.code is ErrorCode.INVALID_EXECUTABLE


def test_invalid_executable_not_file(tmp_path: Path) -> None:
    d = tmp_path / "dir"
    d.mkdir()
    with pytest.raises(DomainError) as ei:
        resolve_executable(str(d))
    assert ei.value.code is ErrorCode.INVALID_EXECUTABLE


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes and owners")
def test_invalid_executable_not_executable(tmp_path: Path) -> None:
    f = tmp_path / "script"
    f.write_text("#!/bin/sh\n")
    f.chmod(0o644)
    with pytest.raises(DomainError) as ei:
        resolve_executable(str(f))
    assert ei.value.code is ErrorCode.INVALID_EXECUTABLE


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes and owners")
def test_executable_owner_mismatch(owned_python: Path) -> None:
    # Force euid mismatch without needing another OS user.
    with (
        patch("tth_opencode.shared.paths.os.geteuid", return_value=os.geteuid() + 1),
        pytest.raises(DomainError) as ei,
    ):
        resolve_executable(str(owned_python))
    assert ei.value.code is ErrorCode.EXECUTABLE_OWNER_MISMATCH


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes and owners")
def test_effective_access_fallback_and_stat_failure(tmp_path: Path, owned_python: Path) -> None:
    def _access_raises(*_a: object, **_k: object) -> bool:
        raise TypeError("no effective_ids")

    with patch.object(paths_mod.os, "access", side_effect=_access_raises):
        assert effective_access(owned_python) is True

    with (
        patch.object(Path, "stat", side_effect=OSError("gone")),
        pytest.raises(DomainError) as ei,
    ):
        paths_mod._check_ownership(tmp_path / "x")
    assert ei.value.code is ErrorCode.INVALID_EXECUTABLE

    with (
        patch("tth_opencode.shared.paths.sys.platform", "win32"),
        patch(
            "tth_opencode.shared.paths._windows_file_and_token_sids",
            side_effect=ImportError("no pywin32"),
        ),
        pytest.raises(DomainError) as win,
    ):
        paths_mod._check_ownership_windows(owned_python)
    assert win.value.code is ErrorCode.INVALID_EXECUTABLE

    with (
        patch("tth_opencode.shared.paths.sys.platform", "win32"),
        patch(
            "tth_opencode.shared.paths._windows_file_and_token_sids",
            side_effect=RuntimeError("acl boom"),
        ),
        pytest.raises(DomainError) as win2,
    ):
        paths_mod._check_ownership_windows(owned_python)
    assert win2.value.code is ErrorCode.INVALID_EXECUTABLE

    with (
        patch("tth_opencode.shared.paths.sys.platform", "win32"),
        patch(
            "tth_opencode.shared.paths._windows_file_and_token_sids",
            return_value=("owner", "other"),
        ),
        pytest.raises(DomainError) as mismatch,
    ):
        paths_mod._check_ownership_windows(owned_python)
    assert mismatch.value.code is ErrorCode.EXECUTABLE_OWNER_MISMATCH


def test_effective_access_on_windows_skips_effective_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Not executable for the POSIX fallback, so only the Windows branch passes.
    exe = tmp_path / "tool"
    exe.write_text("x", encoding="utf-8")
    monkeypatch.setattr(paths_mod.sys, "platform", "win32")

    def access_ok(path: object, mode: object) -> bool:
        del path, mode
        return True

    monkeypatch.setattr(paths_mod.os, "access", access_ok)
    assert effective_access(exe) is True


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes and owners")
def test_effective_access_group_and_other_bits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exe = tmp_path / "tool"
    exe.write_text("x", encoding="utf-8")

    class Stat:
        def __init__(self, mode: int, uid: int, gid: int) -> None:
            self.st_mode = mode
            self.st_uid = uid
            self.st_gid = gid

    def boom(*_a: object, **_k: object) -> bool:
        raise TypeError("no effective_ids")

    def stat_group(_self: Path) -> Stat:
        return Stat(0o010, uid=2, gid=20)

    def stat_other(_self: Path) -> Stat:
        return Stat(0o001, uid=2, gid=30)

    def empty_groups() -> list[int]:
        return []

    monkeypatch.setattr(paths_mod.os, "access", boom)
    monkeypatch.setattr(paths_mod.os, "geteuid", lambda: 1)
    monkeypatch.setattr(paths_mod.os, "getegid", lambda: 20)
    monkeypatch.setattr(paths_mod.os, "getgroups", lambda: [20])
    monkeypatch.setattr(Path, "stat", stat_group)
    assert effective_access(exe) is True
    monkeypatch.setattr(Path, "stat", stat_other)
    monkeypatch.setattr(paths_mod.os, "getgroups", empty_groups)
    assert effective_access(exe) is True


def test_windows_ownership_reads_sids_through_pywin32(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exe = tmp_path / "tool"
    exe.write_text("x", encoding="utf-8")
    monkeypatch.setattr(paths_mod.sys, "platform", "win32")

    class FakeSec:
        OWNER_SECURITY_INFORMATION = 1
        TOKEN_QUERY = 8
        TokenUser = 1

        @staticmethod
        def GetFileSecurity(_path: str, _info: object) -> object:
            return SimpleNamespace(
                GetSecurityDescriptorOwner=lambda: "owner-sid",
            )

        @staticmethod
        def OpenProcessToken(_proc: object, _access: object) -> object:
            return "token"

        @staticmethod
        def GetTokenInformation(_token: object, _cls: object) -> tuple[str]:
            return ("owner-sid",)

    class FakeApi:
        @staticmethod
        def GetCurrentProcess() -> object:
            return "proc"

        @staticmethod
        def CloseHandle(_handle: object) -> None:
            return None

    monkeypatch.setitem(sys.modules, "win32security", FakeSec)
    monkeypatch.setitem(sys.modules, "win32api", FakeApi)
    owner, user = paths_mod._windows_file_and_token_sids(exe)
    assert owner == user == "owner-sid"
    paths_mod._check_ownership_windows(exe)


def test_check_ownership_dispatches_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exe = tmp_path / "tool"
    exe.write_text("x", encoding="utf-8")
    called: list[Path] = []
    monkeypatch.setattr(paths_mod.sys, "platform", "win32")

    def record_windows(path: Path) -> None:
        called.append(path)

    monkeypatch.setattr(
        paths_mod,
        "_check_ownership_windows",
        record_windows,
    )
    paths_mod._check_ownership(exe)
    assert called == [exe]


def test_resolve_launch_paths_ok(workdir: Path, owned_python: Path) -> None:
    exe, wd, roots = resolve_launch_paths(
        executable_path=str(owned_python),
        working_directory=str(workdir),
        workspace_roots=(str(workdir),),
    )
    assert exe.is_file()
    assert wd.is_dir()
    assert roots[0].is_dir()


@pytest.mark.skipif(os.name == "nt", reason="effective_ids is Unix-only")
def test_execute_check_uses_effective_ids(owned_python: Path) -> None:
    real_access = os.access

    def access(path: object, mode: int, *, effective_ids: bool = False) -> bool:
        assert effective_ids
        return real_access(path, mode, effective_ids=True)  # type: ignore[arg-type]

    with patch("tth_opencode.shared.paths.os.access", side_effect=access):
        assert resolve_executable(str(owned_python)) == owned_python.resolve()


def test_resolve_kind_executable_uses_env_then_path(
    owned_python: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TALKTOHARNESSES_OPENCODE_EXECUTABLE", str(owned_python))
    assert resolve_kind_executable(HarnessKind.OPENCODE) == owned_python.resolve()

    monkeypatch.delenv("TALKTOHARNESSES_OPENCODE_EXECUTABLE")

    def found(_name: str) -> str:
        return str(owned_python)

    monkeypatch.setattr(
        "tth_opencode.shared.paths.shutil.which",
        found,
    )
    assert resolve_kind_executable(HarnessKind.OPENCODE) == owned_python.resolve()


def test_resolve_kind_executable_missing_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TALKTOHARNESSES_OPENCODE_EXECUTABLE", raising=False)

    def missing(_name: str) -> None:
        return None

    monkeypatch.setattr("tth_opencode.shared.paths.shutil.which", missing)
    with pytest.raises(DomainError) as exc:
        resolve_kind_executable(HarnessKind.OPENCODE)
    assert exc.value.code is ErrorCode.INVALID_EXECUTABLE
    assert "opencode" in exc.value.message
    assert exc.value.details == {
        "reason": "not_found_on_path",
        "kind": "opencode",
        "executable": "opencode",
        "variable": "TALKTOHARNESSES_OPENCODE_EXECUTABLE",
        "variable_set": False,
    }


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes and owners")
@pytest.mark.parametrize("configured", [True, False])
def test_an_owner_mismatch_names_the_cli_and_the_variable_to_set(
    owned_python: Path, monkeypatch: pytest.MonkeyPatch, configured: bool
) -> None:
    variable = "TALKTOHARNESSES_OPENCODE_EXECUTABLE"

    def found(_name: str) -> str:
        return str(owned_python)

    monkeypatch.setattr("tth_opencode.shared.paths.shutil.which", found)
    monkeypatch.delenv(variable, raising=False)
    if configured:
        monkeypatch.setenv(variable, str(owned_python))
    with (
        patch("tth_opencode.shared.paths.os.geteuid", return_value=os.geteuid() + 1),
        pytest.raises(DomainError) as exc,
    ):
        resolve_kind_executable(HarnessKind.OPENCODE)
    assert exc.value.code is ErrorCode.EXECUTABLE_OWNER_MISMATCH
    assert exc.value.details["reason"] == "owner_mismatch"
    assert exc.value.details["executable"] == "opencode"
    message = public_message(exc.value.code, details=exc.value.details)
    assert (f"named by {variable}" in message) is configured
    assert f"set {variable} to a copy that user owns" in message


def test_resolve_kind_executable_does_not_fallback_from_invalid_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        "TALKTOHARNESSES_OPENCODE_EXECUTABLE",
        str(tmp_path / "missing-grok"),
    )

    def fail(_name: str) -> str:
        pytest.fail("PATH fallback must not run")

    monkeypatch.setattr(
        "tth_opencode.shared.paths.shutil.which",
        fail,
    )
    with pytest.raises(DomainError) as exc:
        resolve_kind_executable(HarnessKind.OPENCODE)
    assert exc.value.code is ErrorCode.INVALID_EXECUTABLE


def test_resolve_kind_executable_does_not_fallback_from_empty_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TALKTOHARNESSES_OPENCODE_EXECUTABLE", "")

    def fail(_name: str) -> str:
        pytest.fail("PATH fallback must not run")

    monkeypatch.setattr(
        "tth_opencode.shared.paths.shutil.which",
        fail,
    )
    with pytest.raises(DomainError) as exc:
        resolve_kind_executable(HarnessKind.OPENCODE)
    assert exc.value.code is ErrorCode.INVALID_EXECUTABLE


def test_resolve_kind_executable_rejects_sdk_kinds() -> None:
    with pytest.raises(DomainError) as exc:
        resolve_kind_executable(HarnessKind.CLAUDE)
    assert exc.value.code is ErrorCode.INVALID_EXECUTABLE


def test_harness_configuration_rejects_legacy_executable_path() -> None:
    from tth_types.harness import HarnessConfiguration

    with pytest.raises(ValidationError):
        HarnessConfiguration.model_validate_json(
            '{"kind":"grok","working_directory":"/tmp","executable_path":"/old/grok"}'
        )


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="needs POSIX permissions that bind"
)
def test_resolve_directory_refuses_one_it_cannot_enter(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o600)
    with pytest.raises(DomainError) as exc:
        resolve_directory(str(locked), error_code=ErrorCode.WORKING_DIRECTORY_NOT_FOUND)
    assert exc.value.code is ErrorCode.WORKING_DIRECTORY_NOT_FOUND
    assert exc.value.details["reason"] == "cannot_enter"


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="needs POSIX permissions that bind"
)
def test_what_a_locked_parent_hides_is_not_called_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    project = home / "project"
    project.mkdir(parents=True)
    executable = home / "opencode"
    executable.write_text("#!/bin/sh\n")
    executable.chmod(0o755)
    monkeypatch.setenv("TALKTOHARNESSES_OPENCODE_EXECUTABLE", str(executable))
    home.chmod(0)
    try:
        with pytest.raises(DomainError) as directory:
            resolve_directory(str(project), error_code=ErrorCode.WORKING_DIRECTORY_NOT_FOUND)
        with pytest.raises(DomainError) as cli:
            resolve_kind_executable(HarnessKind.OPENCODE)
    finally:
        home.chmod(0o755)
    assert public_message(directory.value.code, details=directory.value.details) == (
        "the working directory cannot be entered by the user the harness runs as; "
        "check its permissions and those of the directories above it"
    )
    assert public_message(cli.value.code, details=cli.value.details) == (
        "the opencode CLI, named by TALKTOHARNESSES_OPENCODE_EXECUTABLE, cannot be reached by "
        "the user the harness runs as; check the permissions of the directories above it"
    )


def test_a_refused_fork_is_the_process_limit_not_the_cli() -> None:
    with pytest.raises(DomainError) as exc, naming_executable(HarnessKind.OPENCODE):
        raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")
    assert exc.value.code is ErrorCode.SANDBOX_UNAVAILABLE
    assert exc.value.details == {"kind": "opencode", "reason": "process_limit_reached"}
