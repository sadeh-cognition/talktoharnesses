"""The in-container workspace setup runner, exercised on the host with bash."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from talktoharnesses.remote import workspace_runner

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="bash and flock")

_RUNNER = Path(workspace_runner.__file__)
Result = tuple[int, str, list[dict[str, object]]]


def _argv(repo: Path, state: Path, *, timeout: float = 10.0, image_id: str = "img-1") -> list[str]:
    return [
        "--working-directory",
        str(repo),
        "--state-dir",
        str(state),
        "--timeout",
        str(timeout),
        "--image-id",
        image_id,
        "--kind",
        "codex",
    ]


def _phases(stderr: str) -> list[dict[str, object]]:
    return [json.loads(line) for line in stderr.splitlines() if line.strip()]


def _run_subprocess(
    repo: Path,
    state: Path,
    *,
    timeout: float = 10.0,
    image_id: str = "img-1",
    env: dict[str, str] | None = None,
) -> Result:
    """Run the runner exactly as the proxy ships it: ``python -c <source>``."""
    completed = subprocess.run(
        [sys.executable, "-c", _RUNNER.read_text(encoding="utf-8")]
        + _argv(repo, state, timeout=timeout, image_id=image_id),
        capture_output=True,
        text=True,
        env={**os.environ, **(env or {})},
        check=False,
    )
    return completed.returncode, completed.stdout, _phases(completed.stderr)


@pytest.fixture
def run(capfd: pytest.CaptureFixture[str]) -> Callable[..., Result]:
    """Run the runner in-process (for coverage) with the same result shape."""

    def _run(
        repo: Path,
        state: Path,
        *,
        timeout: float = 10.0,
        image_id: str = "img-1",
    ) -> Result:
        capfd.readouterr()
        code = workspace_runner.main(_argv(repo, state, timeout=timeout, image_id=image_id))
        captured = capfd.readouterr()
        return code, captured.out, _phases(captured.err)

    return _run


def _write_setup(repo: Path, script: str) -> None:
    (repo / ".tth").mkdir(exist_ok=True)
    (repo / ".tth" / "setup.sh").write_text(script)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    return path


@pytest.fixture
def state(tmp_path: Path) -> Path:
    return tmp_path / "state"


def test_absent_setup_file_runs_nothing(
    repo: Path, state: Path, run: Callable[..., Result]
) -> None:
    code, out, phases = run(repo, state)

    assert code == 0
    assert out == ""
    assert phases == [{"phase": "absent", "setup_file": ".tth/setup.sh"}]
    assert not state.exists()


def test_first_run_executes_and_stamps_then_second_run_skips(
    repo: Path, state: Path, run: Callable[..., Result]
) -> None:
    _write_setup(repo, "echo hello from $PWD\n")

    code, out, phases = run(repo, state)

    assert code == 0
    assert out == f"hello from {repo}\n"
    assert [phase["phase"] for phase in phases] == ["start", "end"]
    assert phases[1]["exit_code"] == 0
    stamp = workspace_runner.read_stamp(state)
    assert stamp == phases[1]["stamp"]
    assert (state / workspace_runner.LOG_FILENAME).read_text() == out

    code, out, phases = run(repo, state)

    assert code == 0
    assert out == ""
    assert phases == [{"phase": "skip", "stamp": stamp}]


def _change_script(repo: Path) -> dict[str, str]:
    _write_setup(repo, "echo changed\n")
    return {}


def _change_root_lockfile(repo: Path) -> dict[str, str]:
    (repo / "uv.lock").write_text("version = 2\n")
    return {}


def _change_nested_lockfile(repo: Path) -> dict[str, str]:
    (repo / "frontend" / "package-lock.json").write_text("{}\n")
    return {}


def _change_image(repo: Path) -> dict[str, str]:
    return {"image_id": "img-2"}


@pytest.mark.parametrize(
    "invalidate",
    [_change_script, _change_root_lockfile, _change_nested_lockfile, _change_image],
    ids=["script", "root-lockfile", "nested-lockfile", "image"],
)
def test_stamp_inputs_invalidate_the_stamp(
    repo: Path,
    state: Path,
    invalidate: Callable[[Path], dict[str, str]],
    run: Callable[..., Result],
) -> None:
    """``invalidate`` changes one stamp input and returns the next run's arguments."""
    (repo / "frontend").mkdir()
    (repo / "frontend" / "package.json").write_text("{}\n")
    _write_setup(repo, "echo run\n")
    assert run(repo, state)[0] == 0
    assert run(repo, state)[2][0]["phase"] == "skip"

    rerun = invalidate(repo)

    assert [phase["phase"] for phase in run(repo, state, **rerun)[2]] == ["start", "end"]


def test_manifests_written_by_the_script_are_stamped(
    repo: Path, state: Path, run: Callable[..., Result]
) -> None:
    """npm install creates package-lock.json; the next session must still skip."""
    _write_setup(repo, "echo '{}' > package-lock.json\n")

    assert run(repo, state)[0] == 0

    assert run(repo, state)[2][0]["phase"] == "skip"


_CONFLICTED = "<<<<<<< feature\nours\n=======\ntheirs\n>>>>>>> master\n"


@pytest.mark.parametrize(
    "name", ["pyproject.toml", "go.mod", "frontend/package.json", ".tth/setup.sh"]
)
@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_conflict_markers_hold_the_script_back_until_they_are_resolved(
    repo: Path, state: Path, run: Callable[..., Result], name: str, newline: str
) -> None:
    """Setup would likely fail on them and keep out the session that resolves them."""
    (repo / "frontend").mkdir()
    _write_setup(repo, "echo ran\n")
    assert run(repo, state)[0] == 0
    stamp = workspace_runner.read_stamp(state)
    before = (repo / name).read_text() if (repo / name).exists() else "{}\n"
    (repo / name).write_text(before + _CONFLICTED, newline=newline)

    assert run(repo, state) == (0, "", [{"phase": "conflicted", "conflicts": [name]}])
    assert workspace_runner.read_stamp(state) == stamp

    (repo / name).write_text(before + "# resolved\n")
    code, out, phases = run(repo, state)

    assert (code, out) == (0, "ran\n")
    assert [phase["phase"] for phase in phases] == ["start", "end"]


@pytest.mark.parametrize("left", ["<<<<<<< feature\nours\n", "theirs\n>>>>>>> master\n"])
def test_a_half_resolved_conflict_holds_the_script_back(
    repo: Path, state: Path, run: Callable[..., Result], left: str
) -> None:
    """As when a session stops midway: the next one has to be able to finish."""
    _write_setup(repo, "echo ran\n")
    (repo / "pyproject.toml").write_text(left)

    assert run(repo, state) == (
        0,
        "",
        [{"phase": "conflicted", "conflicts": ["pyproject.toml"]}],
    )


def test_undoing_a_conflicted_merge_matches_the_earlier_stamp(
    repo: Path, state: Path, run: Callable[..., Result]
) -> None:
    """As after ``git merge --abort``: the environment still fits the files."""
    _write_setup(repo, "echo ran\n")
    manifest = repo / "pyproject.toml"
    manifest.write_text("[project]\n")
    assert run(repo, state)[0] == 0
    manifest.write_text(_CONFLICTED)
    assert run(repo, state)[2][0]["phase"] == "conflicted"

    manifest.write_text("[project]\n")

    stamp = workspace_runner.read_stamp(state)
    assert run(repo, state) == (0, "", [{"phase": "skip", "stamp": stamp}])


def test_marker_like_lines_and_conflicts_elsewhere_do_not_hold_the_script_back(
    repo: Path, state: Path, run: Callable[..., Result]
) -> None:
    (repo / "requirements.txt").write_text("# Pinned\n=======\n# <<<<<<< none >>>>>>> here\n")
    (repo / "log.md").write_text(_CONFLICTED)
    _write_setup(repo, "echo ran\n")

    assert run(repo, state)[1] == "ran\n"


def test_stamp_ignores_hidden_and_dependency_directories(repo: Path) -> None:
    _write_setup(repo, "true\n")
    for directory in (".git", "node_modules", ".venv", "frontend"):
        (repo / directory).mkdir()
        (repo / directory / "package.json").write_text("{}\n")

    inputs = [path.relative_to(repo).as_posix() for path in workspace_runner.stamp_inputs(repo)]

    assert inputs == ["frontend/package.json"]


def test_failing_script_reports_exit_code_and_leaves_no_stamp(
    repo: Path, state: Path, run: Callable[..., Result]
) -> None:
    _write_setup(repo, "echo about to fail\nexit 7\necho unreachable\n")

    code, out, phases = run(repo, state)

    assert code == workspace_runner.EXIT_SCRIPT_FAILED
    assert out == "about to fail\n"
    assert phases[-1]["phase"] == "end"
    assert phases[-1]["exit_code"] == 7
    assert workspace_runner.read_stamp(state) is None


def test_errexit_stops_the_script_at_the_first_failure(
    repo: Path, state: Path, run: Callable[..., Result]
) -> None:
    _write_setup(repo, "false\necho unreachable\n")

    code, out, phases = run(repo, state)

    assert code == workspace_runner.EXIT_SCRIPT_FAILED
    assert out == ""
    assert phases[-1]["exit_code"] == 1


def test_timeout_kills_the_whole_process_group(
    repo: Path, state: Path, run: Callable[..., Result]
) -> None:
    marker = repo / "alive"
    _write_setup(repo, f"(sleep 30; touch {marker}) &\nsleep 30\n")

    started = time.monotonic()
    code, _, phases = run(repo, state, timeout=0.2)

    assert code == workspace_runner.EXIT_TIMEOUT
    assert phases[-1]["phase"] == "timeout"
    assert time.monotonic() - started < 5
    time.sleep(0.1)
    assert not marker.exists()
    assert workspace_runner.read_stamp(state) is None


def test_script_environment_is_a_whitelist(repo: Path, state: Path) -> None:
    _write_setup(repo, "env | sort\n")

    _, out, _ = _run_subprocess(
        repo,
        state,
        env={
            "TTH_SPLIT_TOKEN": "secret",
            "DJANGO_SETTINGS_MODULE": "tth_codex.settings",
            "OPENAI_API_KEY": "provider",
            "UV_CACHE_DIR": "/data/uv/cache",
            "npm_config_cache": "/data/npm/cache",
            "COREPACK_HOME": "/data/corepack",
            "HTTPS_PROXY": "http://tth-gateway.invalid:8080",
            "SSL_CERT_FILE": "/etc/tth/ca.pem",
        },
    )

    lines = out.splitlines()
    assert "UV_CACHE_DIR=/data/uv/cache" in lines
    assert "npm_config_cache=/data/npm/cache" in lines
    assert "COREPACK_HOME=/data/corepack" in lines
    assert "HTTPS_PROXY=http://tth-gateway.invalid:8080" in lines
    assert "SSL_CERT_FILE=/etc/tth/ca.pem" in lines
    assert "TTH_WORKSPACE_SETUP=1" in lines
    assert "TTH_HARNESS_KIND=codex" in lines
    assert "USER=agent" in lines
    assert not any(line.startswith("TTH_SPLIT_TOKEN=") for line in lines)
    assert not any(line.startswith("DJANGO_SETTINGS_MODULE=") for line in lines)
    assert not any(line.startswith("OPENAI_API_KEY=") for line in lines)


def test_setup_environment_defaults() -> None:
    env = workspace_runner.setup_environment(
        {"PATH": "/usr/bin", "HOME": "/home/agent"}, kind="grok"
    )

    assert env["PATH"] == "/usr/bin"
    assert env["HOME"] == "/home/agent"
    assert env["LANG"] == "C.UTF-8"
    assert env["TERM"] == "dumb"
    assert env["TTH_HARNESS_KIND"] == "grok"


def _wait_for_path(path: Path, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        assert time.monotonic() < deadline, f"timed out waiting for {path}"
        time.sleep(0.01)


def _run_contending_pair(
    repo: Path,
    first_state: Path,
    second_state: Path,
    *,
    entered: Path,
    release: Path,
    wait_message: str,
) -> list[Result]:
    results: list[Result] = []

    def worker(target_state: Path) -> None:
        results.append(_run_subprocess(repo, target_state))

    first = threading.Thread(target=worker, args=(first_state,))
    second = threading.Thread(target=worker, args=(second_state,))
    first.start()
    try:
        _wait_for_path(entered)
        second.start()
        time.sleep(0.15)
        assert second.is_alive(), wait_message
    finally:
        release.touch()
        first.join(timeout=10)
        if second.is_alive():
            second.join(timeout=10)
    return results


def test_concurrent_runs_serialize_on_the_state_lock(repo: Path, state: Path) -> None:
    entered = repo / "entered"
    release = repo / "release"
    _write_setup(
        repo,
        f"touch {entered}\nwhile [ ! -f {release} ]; do sleep 0.01; done\necho done\n",
    )
    results = _run_contending_pair(
        repo,
        state,
        state,
        entered=entered,
        release=release,
        wait_message="second run did not wait on the state lock",
    )

    phases = sorted(str(result[2][-1]["phase"]) for result in results)
    # One run did the work; the other waited for the lock and then skipped.
    assert phases == ["end", "skip"]


def test_kinds_sharing_a_directory_take_turns(repo: Path, tmp_path: Path) -> None:
    """Each kind has its own state directory; the working directory's lock still
    keeps two kinds' scripts from running in it at once."""
    entered = repo / "entered"
    release = repo / "release"
    _write_setup(
        repo,
        "mkdir running || exit 9\n"
        f"if [ ! -f {entered} ]; then touch {entered}; "
        f"while [ ! -f {release} ]; do sleep 0.01; done; fi\n"
        "rmdir running\n",
    )
    results = _run_contending_pair(
        repo,
        tmp_path / "state-codex",
        tmp_path / "state-claude",
        entered=entered,
        release=release,
        wait_message="second kind did not wait on the directory lock",
    )

    # Both kinds ran (neither has the other's stamp), one after the other.
    assert sorted(result[0] for result in results) == [0, 0]
    assert [str(result[2][-1]["phase"]) for result in results] == ["end", "end"]


def test_parse_proc_stat_handles_parens_and_malformed_lines() -> None:
    assert workspace_runner._parse_proc_stat("42 (my (weird) proc) S 1 99 99") == ("S", 99)
    assert workspace_runner._parse_proc_stat("42 (sleep) Z 1 99 99") == ("Z", 99)
    assert workspace_runner._parse_proc_stat("malformed") is None
    assert workspace_runner._parse_proc_stat("42 (cmd) S 1 notanint") is None


def test_has_live_proc_member_ignores_zombies_and_handles_errors(tmp_path: Path) -> None:
    proc = tmp_path / "proc"
    (proc / "10").mkdir(parents=True)
    (proc / "10" / "stat").write_text("10 (sleep) Z 1 500 500\n")
    (proc / "11").mkdir()
    (proc / "11" / "stat").write_text("11 (dead) X 1 500 500\n")
    (proc / "12").mkdir()
    (proc / "12" / "stat").write_text("12 (other) S 1 999 999\n")
    (proc / "self").mkdir()

    assert workspace_runner._has_live_proc_member(500, proc_root=proc) is False

    (proc / "13").mkdir()
    (proc / "13" / "stat").write_text("13 (child (sub)) S 1 500 500\n")
    assert workspace_runner._has_live_proc_member(500, proc_root=proc) is True

    # Missing or unreadable /proc conservatively reports the group alive.
    assert workspace_runner._has_live_proc_member(500, proc_root=tmp_path / "absent") is True


def test_group_alive_handles_killpg_permission_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def _deny(_pgid: int, _sig: int) -> None:
        raise PermissionError("not permitted")

    monkeypatch.setattr(workspace_runner.os, "killpg", _deny)
    assert workspace_runner._group_alive(12345) is True


def test_lock_timeout_when_another_kind_holds_the_directory(
    repo: Path, state: Path, run: Callable[..., Result]
) -> None:
    _write_setup(repo, "echo run\n")
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl, os, sys, time; fd = os.open(sys.argv[1], os.O_RDONLY); "
            "fcntl.flock(fd, fcntl.LOCK_EX); print('held', flush=True); time.sleep(5)",
            str(repo),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "held"

        code, _, phases = run(repo, state, timeout=0.08)

        assert code == workspace_runner.EXIT_LOCK_TIMEOUT
        assert phases == [{"phase": "lock_timeout"}]
    finally:
        holder.kill()
        holder.wait()


def test_directory_that_cannot_be_locked_still_runs(
    repo: Path, state: Path, run: Callable[..., Result], monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno
    import fcntl

    _write_setup(repo, "echo run\n")
    real_flock = fcntl.flock

    def flock(fd: int, operation: int) -> None:
        if os.path.samefile(f"/proc/self/fd/{fd}", repo):
            raise OSError(errno.ENOLCK, "No locks available")
        real_flock(fd, operation)

    monkeypatch.setattr(fcntl, "flock", flock)

    code, out, phases = run(repo, state)

    assert code == 0
    assert out == "run\n"
    assert [phase["phase"] for phase in phases] == ["start", "end"]

    assert phases[0]["directory_lock"] is False

    code, out, phases = run(repo, state)
    assert code == 0
    assert out == ""
    assert phases[0]["phase"] == "skip"
    assert phases[0]["directory_lock"] is False


def test_lock_timeout_when_another_run_holds_the_lock(
    repo: Path, state: Path, run: Callable[..., Result]
) -> None:
    _write_setup(repo, "echo run\n")
    state.mkdir()
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl, sys, time; f = open(sys.argv[1], 'a+'); "
            "fcntl.flock(f, fcntl.LOCK_EX); print('held', flush=True); time.sleep(5)",
            str(state / workspace_runner.LOCK_FILENAME),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "held"

        code, _, phases = run(repo, state, timeout=0.08)

        assert code == workspace_runner.EXIT_LOCK_TIMEOUT
        assert phases == [{"phase": "lock_timeout"}]
    finally:
        holder.kill()
        holder.wait()


def test_runner_error_is_reported_not_raised(
    repo: Path, state: Path, run: Callable[..., Result], monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_setup(repo, "true\n")

    def explode(*args: object, **kwargs: object) -> str:
        raise OSError("disk full")

    monkeypatch.setattr(workspace_runner, "compute_stamp", explode)

    code, _, phases = run(repo, state)

    assert code == workspace_runner.EXIT_RUNNER_ERROR
    assert phases == [{"phase": "error", "message": "OSError: disk full"}]


def test_read_stamp_tolerates_missing_or_malformed_records(state: Path) -> None:
    assert workspace_runner.read_stamp(state) is None
    state.mkdir()
    (state / workspace_runner.STAMP_FILENAME).write_text("not json")
    assert workspace_runner.read_stamp(state) is None
    (state / workspace_runner.STAMP_FILENAME).write_text('["list"]')
    assert workspace_runner.read_stamp(state) is None
    (state / workspace_runner.STAMP_FILENAME).write_text('{"stamp": 7}')
    assert workspace_runner.read_stamp(state) is None


def test_timeout_kills_children_that_outlive_the_shell(
    repo: Path, state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """bash dies on SIGTERM at once; a child ignoring it must still be killed."""
    monkeypatch.setattr(workspace_runner, "TERMINATE_GRACE_SECONDS", 0.1)
    state.mkdir()
    marker = repo / "escaped"
    _write_setup(repo, f"(trap '' TERM; sleep 0.4; touch {marker}) &\nwait\n")

    started = time.monotonic()
    exit_code, _ = workspace_runner.run_script(repo, state_dir=state, timeout=0.15, environment={})

    assert exit_code is None
    assert time.monotonic() - started < 5
    # Past the moment the escaped child would have touched the marker.
    time.sleep(max(0.0, started + 0.5 - time.monotonic()))
    assert not marker.exists()


def test_windows_terminate_group_suppresses_kill_permission_error_and_closes_log(
    repo: Path, state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state.mkdir()
    _write_setup(repo, "echo hi\n")
    taskkill_calls: list[tuple[list[str], float | None]] = []
    closed_logs: list[bool] = []

    class _FakeTee(workspace_runner._Tee):
        def close(self) -> None:
            closed_logs.append(True)
            super().close()

    class _FakeStdout:
        def read(self, _n: int = 4096) -> bytes:
            return b""

    class _FakeProc:
        pid = 4242
        returncode: int | None = None
        stdout = _FakeStdout()

        def wait(self, timeout: float | None = None) -> int:
            if self.returncode is None and timeout is not None and timeout < 1.0:
                raise subprocess.TimeoutExpired(["bash"], timeout)
            self.returncode = 1
            return 1

        def poll(self) -> int | None:
            return self.returncode

        def kill(self) -> None:
            raise PermissionError(5, "Access is denied")

    def fake_run(
        argv: list[str],
        *,
        capture_output: bool = False,
        check: bool = False,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        del capture_output, check
        taskkill_calls.append((argv, timeout))
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    def fake_popen(*_args: object, **_kwargs: object) -> _FakeProc:
        return _FakeProc()

    def failing_popen(*_args: object, **_kwargs: object) -> _FakeProc:
        raise OSError("spawn failed")

    monkeypatch.setattr(workspace_runner.sys, "platform", "win32")
    monkeypatch.setattr(workspace_runner, "_Tee", _FakeTee)
    monkeypatch.setattr(workspace_runner.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(workspace_runner.subprocess, "run", fake_run)

    exit_code, duration_ms = workspace_runner.run_script(
        repo, state_dir=state, timeout=0.05, environment={}
    )

    assert exit_code is None
    assert duration_ms >= 0
    assert closed_logs == [True]
    assert len(taskkill_calls) == 1
    assert taskkill_calls[0][0][:4] == ["taskkill", "/F", "/T", "/PID"]
    assert taskkill_calls[0][1] is not None and taskkill_calls[0][1] > 0

    # Also verify tee is closed when Popen raises an exception.
    closed_logs.clear()
    monkeypatch.setattr(workspace_runner.subprocess, "Popen", failing_popen)
    with pytest.raises(OSError, match="spawn failed"):
        workspace_runner.run_script(repo, state_dir=state, timeout=0.05, environment={})
    assert closed_logs == [True]
