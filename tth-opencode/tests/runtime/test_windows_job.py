"""Windows Job Object helpers — exercise win32 branches via stubs."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest
from tth_types.enums import ErrorCode
from tth_types.errors import DomainError

from tth_opencode.shared import process_tree, windows_job


@pytest.mark.skipif(sys.platform == "win32", reason="checks the guards of other platforms")
def test_non_windows_guards() -> None:
    with pytest.raises(RuntimeError):
        windows_job.create_kill_on_close_job()
    with pytest.raises(RuntimeError):
        windows_job.assign_process_to_job(object(), object())
    with pytest.raises(RuntimeError):
        windows_job.resume_process(object())
    windows_job.terminate_job(object())
    windows_job.close_job(object())


def test_windows_job_happy_path(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    class FakeWin32Job:
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000

        JobObjectExtendedLimitInformation = 9

        @staticmethod
        def CreateJobObject(_sa: object, _name: str) -> object:
            calls.append("create")
            return object()

        @staticmethod
        def QueryInformationJobObject(_job: object, _info: object) -> dict[str, dict[str, int]]:
            return {"BasicLimitInformation": {"LimitFlags": 0}}

        @staticmethod
        def SetInformationJobObject(_job: object, _info: object, data: object) -> None:
            calls.append("set")
            assert isinstance(data, dict)

        @staticmethod
        def AssignProcessToJobObject(_job: object, _proc: object) -> None:
            calls.append("assign")

        @staticmethod
        def TerminateJobObject(_job: object, _code: int) -> None:
            calls.append("terminate")

    class FakeWin32Api:
        @staticmethod
        def CloseHandle(_handle: object) -> None:
            calls.append("close")

    monkeypatch.setattr(windows_job.sys, "platform", "win32")
    monkeypatch.setitem(__import__("sys").modules, "win32job", FakeWin32Job)
    monkeypatch.setitem(__import__("sys").modules, "win32api", FakeWin32Api)

    job = windows_job.create_kill_on_close_job()
    windows_job.assign_process_to_job(job, object())
    windows_job.terminate_job(job, 7)
    windows_job.close_job(job)
    assert "create" in calls and "set" in calls and "assign" in calls
    assert "terminate" in calls and "close" in calls


def test_resume_process_success_and_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(windows_job.sys, "platform", "win32")

    class FakeNtdll:
        def __init__(self) -> None:
            self.calls: list[int] = []

        def NtResumeProcess(self, handle: int) -> int:
            self.calls.append(handle)
            return 0 if handle == 1 else 0xC0000001

    fake = FakeNtdll()
    monkeypatch.setattr(
        windows_job.ctypes,
        "windll",
        SimpleNamespace(ntdll=fake),
        raising=False,
    )
    # ctypes.windll may not exist on Linux; patch module attribute access path
    monkeypatch.setattr(
        windows_job,
        "ctypes",
        SimpleNamespace(windll=SimpleNamespace(ntdll=fake)),
    )
    windows_job.resume_process(1)
    with pytest.raises(OSError):
        windows_job.resume_process(2)


@pytest.mark.parametrize("fail_at", ["query", "set"])
def test_create_kill_on_close_job_closes_handle_on_error(
    monkeypatch: pytest.MonkeyPatch, fail_at: str
) -> None:
    closed: list[object] = []
    created = object()

    class FakeWin32Job:
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
        JobObjectExtendedLimitInformation = 9

        @staticmethod
        def CreateJobObject(_sa: object, _name: str) -> object:
            return created

        @staticmethod
        def QueryInformationJobObject(_job: object, _info: object) -> dict[str, dict[str, int]]:
            if fail_at == "query":
                raise OSError("query failed")
            return {"BasicLimitInformation": {"LimitFlags": 0}}

        @staticmethod
        def SetInformationJobObject(_job: object, _info: object, _data: object) -> None:
            if fail_at == "set":
                raise OSError("set failed")

    class FakeWin32Api:
        @staticmethod
        def CloseHandle(handle: object) -> None:
            closed.append(handle)

    monkeypatch.setattr(windows_job.sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "win32job", FakeWin32Job)
    monkeypatch.setitem(sys.modules, "win32api", FakeWin32Api)

    with pytest.raises(OSError):
        windows_job.create_kill_on_close_job()
    assert closed == [created]


@pytest.mark.parametrize("argument", ["%PATH%", "a&calc", 'say "hi"', "a|b", "a^b", "!x!", "a\nb"])
def test_a_batch_launcher_gets_no_argument_cmd_would_act_on(argument: str) -> None:
    with pytest.raises(DomainError) as refused:
        process_tree.check_batch_arguments(r"C:\npm\opencode.CMD", ["serve", argument])
    assert refused.value.code is ErrorCode.INVALID_EXECUTABLE
    process_tree.check_batch_arguments(r"C:\bin\opencode.exe", ["serve", argument])
    process_tree.check_batch_arguments(r"C:\npm\opencode.cmd", ["--model", "a/b-1.5:x (y)"])
