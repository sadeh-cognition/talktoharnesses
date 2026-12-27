"""Process-tree teardown and Windows Job lifecycle tests for SubprocessRunner."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path
from types import MappingProxyType
from unittest.mock import MagicMock

import pytest

from tth_harness.agent import subprocess_runner
from tth_harness.agent.subprocess_runner import SubprocessRunner
from tth_harness.shared import process_tree


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    stat = Path(f"/proc/{pid}/stat")
    try:
        return stat.read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except (FileNotFoundError, ProcessLookupError):
        # Gone since the signal, unless the platform has no /proc.
        return not Path("/proc/self").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX process-group grandchild check")
@pytest.mark.asyncio
async def test_grandchild_holding_stdout_after_root_exit_is_killed_on_timeout(
    tmp_path: Path,
) -> None:
    pid_file = tmp_path / "grandchild.pid"
    script = (
        "import subprocess, sys\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(p.pid))\n"
    )
    runner = SubprocessRunner()
    result = await runner.run(
        [sys.executable, "-c", script],
        timeout=0.5,
        max_capture_bytes=1024,
    )
    assert result.timed_out is True
    grandchild_pid = int(pid_file.read_text().strip())
    deadline = time.monotonic() + 5.0
    while _pid_alive(grandchild_pid) and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    assert not _pid_alive(grandchild_pid)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["clean", "timeout", "cancel", "limit", "terminate_all"])
async def test_job_release_only_on_clean_completion_and_close_on_forced_paths(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    events: list[tuple[str, object]] = []
    job = object()
    # On Windows a job handle closes, and kills the job, once nothing holds it.
    real_jobs: list[object] = []

    monkeypatch.setattr(process_tree, "release_job", lambda j: events.append(("release", j)))
    monkeypatch.setattr(process_tree, "close_job", lambda j: events.append(("close", j)))
    monkeypatch.setattr(
        process_tree, "terminate_job", lambda j, code=1: events.append(("terminate", j))
    )

    real_spawn = process_tree.spawn_in_process_tree

    async def spawn_with_fake_job(
        program: str,
        args: list[str],
        *,
        stdin: int | None = None,
        cwd: str | None = None,
        env: MappingProxyType[str, str] | None = None,
    ) -> process_tree.ProcessTree:
        tree = await real_spawn(program, args, stdin=stdin, cwd=cwd, env=env)
        real_jobs.append(tree.job)
        tree.job = job
        return tree

    monkeypatch.setattr(subprocess_runner, "spawn_in_process_tree", spawn_with_fake_job)
    runner = SubprocessRunner()

    if mode == "clean":
        res = await runner.run(
            [sys.executable, "-c", "print('ok')"], timeout=5.0, max_capture_bytes=1024
        )
        assert res.exit_code == 0
        assert ("release", job) in events
        assert ("close", job) not in events
    elif mode == "timeout":
        res = await runner.run(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            timeout=0.1,
            max_capture_bytes=1024,
        )
        assert res.timed_out is True
        assert ("close", job) in events
        assert ("release", job) not in events
    elif mode == "cancel":
        task = asyncio.create_task(
            runner.run(
                [sys.executable, "-c", "import time; time.sleep(10)"],
                timeout=10.0,
                max_capture_bytes=1024,
            )
        )
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert ("close", job) in events
        assert ("release", job) not in events
    elif mode == "limit":
        res = await runner.run(
            [sys.executable, "-c", "print('x' * 50000, flush=True); import time; time.sleep(10)"],
            timeout=5.0,
            max_capture_bytes=16,
            stop_on_limit=True,
        )
        assert res.truncated is True
        assert ("close", job) in events
        assert ("release", job) not in events
    elif mode == "terminate_all":
        task = asyncio.create_task(
            runner.run(
                [sys.executable, "-c", "import time; time.sleep(10)"],
                timeout=10.0,
                max_capture_bytes=1024,
            )
        )
        while not runner._active:
            await asyncio.sleep(0.01)
        runner.terminate_all()
        await task
        assert ("close", job) in events
        assert ("release", job) not in events


def test_terminate_all_suppresses_windows_permission_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    terminated_jobs: list[object] = []
    monkeypatch.setattr(process_tree.sys, "platform", "win32")
    monkeypatch.setattr(process_tree, "terminate_job", lambda j, code=1: terminated_jobs.append(j))

    def make_tree(name: str) -> process_tree.ProcessTree:
        proc = MagicMock()
        proc.returncode = None
        proc.kill.side_effect = PermissionError("access denied after TerminateJobObject")
        return process_tree.ProcessTree(process=proc, job=name)

    runner = SubprocessRunner()
    first = make_tree("job-1")
    second = make_tree("job-2")
    runner._active.add(first)
    runner._active.add(second)

    runner.terminate_all()

    assert set(terminated_jobs) == {"job-1", "job-2"}
    assert first.terminated and second.terminated
