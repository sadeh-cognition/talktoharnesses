"""Run a workspace's repo-declared ``.tth/setup.sh`` inside a sandbox container.

The proxy ships this module's source into the kind's running split container
as ``python3 -c <source> ...`` through ``docker exec`` (see
``sandbox_workspace``), so it must stay standard-library only and runnable on
the sandbox base interpreter. Without a sandbox (``TTH_SANDBOX_BACKEND=none``)
the proxy runs the file itself, on Windows too, as its own user.

Protocol with the proxy:

* stdout carries the setup script's merged stdout/stderr, verbatim;
* stderr carries one JSON object per line with a ``phase`` key:
  ``absent`` (no setup file), ``skip`` (stamp matches), ``conflicted`` (not
  run; ``conflicts`` names the files with merge conflict markers), ``start``,
  ``end`` (with ``exit_code`` and ``duration_ms``), ``timeout``,
  ``lock_timeout`` or ``error``;
* the exit status is 0 for absent/skip/conflicted/success, 1 when the script exited
  non-zero, 2 on timeout, 3 on a runner error and 4 when a lock could not be
  taken in time.

Two locks are taken: the state directory's (one kind's runs of a directory)
and the working directory's own ``flock``, which every kind's sandbox sees on
the same bind-mounted inode, so kinds sharing a checkout set it up one at a
time instead of running ``npm ci`` over each other.

The stamp is a digest of the script, the container image and the workspace's
dependency manifests; it is written only after a successful run so a failed
setup is retried on the next session.

While the script or one of those manifests holds merge conflict markers the
script is not run: it would likely fail on them, which would keep out the
session meant to resolve them. The stamp is left as it was, so the next session
after the resolution runs the script unless the files are back to what the last
successful run left. A conflict in any other file does not hold the script back.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import IO, cast

SETUP_FILE = ".tth/setup.sh"
STAMP_VERSION = "1"
STAMP_FILENAME = "stamp"
LOCK_FILENAME = "lock"
LOG_FILENAME = "setup.log"
LOG_CAP_BYTES = 4 * 1024 * 1024
TERMINATE_GRACE_SECONDS = 10.0
# A run waiting on another's lock starts within this of the lock's release.
_LOCK_POLL_SECONDS = 0.05
_GROUP_POLL_SECONDS = 0.05

EXIT_SCRIPT_FAILED = 1
EXIT_TIMEOUT = 2
EXIT_RUNNER_ERROR = 3
EXIT_LOCK_TIMEOUT = 4

# Dependency manifests and lockfiles whose content invalidates the stamp and
# whose merge conflicts hold the script back.
# Checked in the working directory and one level down (a ``frontend/`` next to
# a Python backend is the common shape).
MANIFEST_NAMES: tuple[str, ...] = (
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "uv.lock",
    "poetry.lock",
    "Pipfile",
    "Pipfile.lock",
    "requirements.txt",
    ".python-version",
    "package.json",
    "package-lock.json",
    "npm-shrinkwrap.json",
    "pnpm-lock.yaml",
    "pnpm-workspace.yaml",
    "yarn.lock",
    "bun.lock",
    "bun.lockb",
    ".nvmrc",
    ".node-version",
    ".tool-versions",
    "Cargo.toml",
    "Cargo.lock",
    "go.mod",
    "go.sum",
    "Gemfile",
    "Gemfile.lock",
)
_SKIPPED_DIRECTORIES = frozenset({"node_modules", ".venv"})
# Either outer marker Git writes, so a half-resolved conflict counts too. A line
# of ``=`` alone does not: it can be an underline in a comment.
_CONFLICT_MARKER = re.compile(rb"^(?:<{7}|>{7}) ", re.MULTILINE)
# flock errors of a filesystem that cannot lock a directory; the run then goes
# ahead without the cross-kind lock, as it did before there was one.
_UNSUPPORTED_LOCK_ERRNOS = frozenset({errno.ENOLCK, errno.EOPNOTSUPP, errno.ENOTSUP})

# Environment the script sees: the inherited entries below plus every variable
# with one of these prefixes (the toolchain caches the sandbox manager injects).
# Provider credentials, the split token and the split's Django settings never
# reach it.
_INHERITED_ENV_NAMES: tuple[str, ...] = (
    "PATH",
    "HOME",
    "LANG",
    "TERM",
    "HTTPS_PROXY",
    "https_proxy",
    "NO_PROXY",
    "no_proxy",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    "NODE_USE_ENV_PROXY",
)
_INHERITED_ENV_PREFIXES: tuple[str, ...] = (
    "UV_",
    "npm_config_",
    "NPM_CONFIG_",
    "COREPACK_",
    "PNPM_",
    "YARN_",
)
_ENV_DEFAULTS: dict[str, str] = {"LANG": "C.UTF-8", "TERM": "dumb"}


def stamp_inputs(working_directory: Path) -> list[Path]:
    """Manifest files that feed the stamp, in a stable order."""
    found: list[Path] = []
    for name in MANIFEST_NAMES:
        candidate = working_directory / name
        if candidate.is_file():
            found.append(candidate)
    try:
        children: list[Path] = sorted(
            child for child in working_directory.iterdir() if child.is_dir()
        )
    except OSError:
        children = []
    for child in children:
        if child.name.startswith(".") or child.name in _SKIPPED_DIRECTORIES:
            continue
        for name in MANIFEST_NAMES:
            candidate = child / name
            if candidate.is_file():
                found.append(candidate)
    return found


def compute_stamp(working_directory: Path, *, image_id: str) -> str:
    digest = hashlib.sha256()
    digest.update(f"v{STAMP_VERSION}\0{image_id}\0".encode())
    digest.update((working_directory / SETUP_FILE).read_bytes())
    for path in stamp_inputs(working_directory):
        relative = path.relative_to(working_directory).as_posix()
        digest.update(f"\0{relative}\0".encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def conflicted_inputs(working_directory: Path) -> list[str]:
    """The setup file and manifests that hold merge conflict markers."""
    return [
        path.relative_to(working_directory).as_posix()
        for path in (working_directory / SETUP_FILE, *stamp_inputs(working_directory))
        if _CONFLICT_MARKER.search(path.read_bytes())
    ]


def setup_environment(environ: dict[str, str], *, kind: str) -> dict[str, str]:
    """The whitelist environment the setup script runs with."""
    result = dict(_ENV_DEFAULTS)
    for name in _INHERITED_ENV_NAMES:
        value = environ.get(name)
        if value:
            result[name] = value
    for name, value in environ.items():
        if name.startswith(_INHERITED_ENV_PREFIXES):
            result[name] = value
    result["USER"] = "agent"
    result["TTH_WORKSPACE_SETUP"] = "1"
    result["TTH_HARNESS_KIND"] = kind
    return result


def host_environment(environ: dict[str, str], *, kind: str) -> dict[str, str]:
    """The environment the setup script runs with outside a sandbox: all of
    ``environ``, which the proxy has already reduced to the user's session."""
    return {
        **_ENV_DEFAULTS,
        **environ,
        "TTH_WORKSPACE_SETUP": "1",
        "TTH_HARNESS_KIND": kind,
    }


def _emit(phase: str, **fields: object) -> None:
    sys.stderr.write(json.dumps({"phase": phase, **fields}) + "\n")
    sys.stderr.flush()


class _Tee:
    """Copies the script's output to stdout and to a capped log file."""

    def __init__(self, log_path: Path) -> None:
        self._log = log_path.open("wb")
        self._written = 0

    def write(self, chunk: bytes) -> None:
        sys.stdout.buffer.write(chunk)
        sys.stdout.buffer.flush()
        if self._written < LOG_CAP_BYTES:
            keep = chunk[: LOG_CAP_BYTES - self._written]
            self._log.write(keep)
            self._written += len(keep)

    def close(self) -> None:
        self._log.close()


def _pump(stream: IO[bytes], tee: _Tee) -> None:
    while True:
        chunk = stream.read(4096)
        if not chunk:
            return
        tee.write(chunk)


class _LockTimeout(Exception):
    pass


class _Aborted(Exception):
    pass


def _take_stdin_lifeline() -> int:
    """Move stdin to a private non-inheritable fd and redirect fd 0 to devnull."""
    lifeline = os.dup(0)
    os.set_inheritable(lifeline, False)
    empty = os.open(os.devnull, os.O_RDONLY)
    try:
        os.dup2(empty, 0)
    finally:
        os.close(empty)
    return lifeline


def _watch_lifeline(lifeline: int, abort: threading.Event) -> None:
    """Set ``abort`` once the parent closes its end of ``lifeline``."""
    try:
        with contextlib.suppress(OSError):
            while os.read(lifeline, 1024):
                pass
    finally:
        with contextlib.suppress(OSError):
            os.close(lifeline)
        abort.set()


def _lock_now(fd: int) -> None:
    """Take an exclusive lock on ``fd`` or raise ``BlockingIOError``."""
    # Imported here, since each platform lacks the other's module and the
    # proxy imports this one everywhere.
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EDEADLK):
                raise BlockingIOError from exc
            raise
        return
    import fcntl

    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _flock_until(fd: int, deadline: float, *, abort: threading.Event | None = None) -> None:
    """Take an exclusive lock on ``fd``, polling until ``deadline``."""
    while True:
        if abort is not None and abort.is_set():
            raise _Aborted
        try:
            _lock_now(fd)
            return
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _LockTimeout from None
            time.sleep(min(_LOCK_POLL_SECONDS, remaining))


def _acquire_locks(
    stack: contextlib.ExitStack,
    state_dir: Path,
    working_directory: Path,
    deadline: float,
    *,
    abort: threading.Event | None = None,
) -> bool:
    """Hold the locks until exit; return whether the directory lock was taken."""
    handle = stack.enter_context((state_dir / LOCK_FILENAME).open("a+"))
    _flock_until(handle.fileno(), deadline, abort=abort)
    if sys.platform == "win32":
        # Windows cannot lock a directory. It needs no second lock either:
        # without sandboxes every kind shares the directory's state above.
        return True
    fd = os.open(working_directory, os.O_RDONLY)
    stack.callback(os.close, fd)
    try:
        _flock_until(fd, deadline, abort=abort)
    except OSError as exc:
        if exc.errno not in _UNSUPPORTED_LOCK_ERRNOS:
            raise
        return False
    return True


def run_script(
    working_directory: Path,
    *,
    state_dir: Path,
    timeout: float,
    environment: dict[str, str],
    bash: str = "/bin/bash",
    abort: threading.Event | None = None,
) -> tuple[int | None, int]:
    """Run the setup script; returns ``(exit_code, duration_ms)``.

    ``exit_code`` is ``None`` when the script was killed for exceeding
    ``timeout``. Raises ``_Aborted`` if ``abort`` is set before completion.
    """
    started = time.monotonic()
    tee = _Tee(state_dir / LOG_FILENAME)
    aborted = False
    timed_out = False
    try:
        process = subprocess.Popen(
            [bash, "-e", SETUP_FILE],
            cwd=working_directory,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        assert process.stdout is not None
        pump = threading.Thread(target=_pump, args=(process.stdout, tee), daemon=True)
        pump.start()
        if abort is None:
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                _terminate_group(process)
        else:
            deadline = started + timeout
            while True:
                if abort.is_set():
                    aborted = True
                    _terminate_group(process, grace=min(TERMINATE_GRACE_SECONDS, 2.0))
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    _terminate_group(process)
                    break
                try:
                    process.wait(timeout=min(_GROUP_POLL_SECONDS, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue
        # A process that escaped the session (setsid) may keep the pipe open; do
        # not let it keep the runner alive.
        pump.join(timeout=TERMINATE_GRACE_SECONDS)
    finally:
        tee.close()
    if aborted:
        raise _Aborted
    duration_ms = int((time.monotonic() - started) * 1000)
    return (None if timed_out else process.returncode, duration_ms)


def _parse_proc_stat(stat: str) -> tuple[str, int] | None:
    """Return ``(state, pgrp)`` from a Linux ``/proc/<pid>/stat`` line."""
    close = stat.rfind(")")
    if close < 0:
        return None
    fields = stat[close + 2 :].split()
    if len(fields) < 3:
        return None
    try:
        return fields[0], int(fields[2])
    except ValueError:
        return None


def _has_live_proc_member(pgid: int, proc_root: Path = Path("/proc")) -> bool:
    """Whether ``proc_root`` contains a non-zombie member of process group ``pgid``."""
    try:
        scanner = os.scandir(proc_root)
    except OSError:
        return True
    saw_stat = False
    with scanner:
        for entry in scanner:
            if not entry.name.isdigit():
                continue
            try:
                stat = (Path(entry.path) / "stat").read_text(encoding="ascii", errors="replace")
            except OSError:
                continue
            saw_stat = True
            parsed = _parse_proc_stat(stat)
            if parsed is not None:
                state, member_pgid = parsed
                if state not in ("Z", "X", "x") and member_pgid == pgid:
                    return True
    return not saw_stat


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # ``killpg(pgid, 0)`` still succeeds when every remaining member of the
    # group is a zombie waiting for PID 1 to reap it (common in containers
    # without an init process). When Linux ``/proc`` is readable, treat the
    # group as alive only while at least one non-zombie member remains.
    return _has_live_proc_member(pgid)


def _terminate_group(process: subprocess.Popen[bytes], *, grace: float | None = None) -> None:
    """SIGTERM the script's process group, then SIGKILL whatever is left.

    The shell (``start_new_session`` made it the group leader) usually dies
    on SIGTERM at once while a child that ignores the signal keeps running,
    so the grace period and the kill are tracked on the whole group, never
    on the shell alone. Windows has no such signal: the tree is killed.
    """
    if sys.platform == "win32":
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                capture_output=True,
                check=False,
                timeout=10.0,
            )
        if process.poll() is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                process.kill()
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            process.wait(timeout=10.0)
        return
    pgid = process.pid
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pgid, signal.SIGTERM)
    deadline = time.monotonic() + (TERMINATE_GRACE_SECONDS if grace is None else grace)
    # poll() reaps the shell so a zombie leader does not keep the group "alive".
    while (process.poll() is None or _group_alive(pgid)) and time.monotonic() < deadline:
        time.sleep(_GROUP_POLL_SECONDS)
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pgid, signal.SIGKILL)
    if process.returncode is None:
        process.wait()


def _write_stamp(state_dir: Path, stamp: str, *, duration_ms: int) -> None:
    record = {"stamp": stamp, "ran_at": time.time(), "duration_ms": duration_ms}
    target = state_dir / STAMP_FILENAME
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(json.dumps(record) + "\n")
    os.replace(temporary, target)


def read_stamp(state_dir: Path) -> str | None:
    try:
        record: object = json.loads((state_dir / STAMP_FILENAME).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    stamp: object = cast(dict[str, object], record).get("stamp")
    return stamp if isinstance(stamp, str) else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="run a workspace's .tth/setup.sh")
    parser.add_argument("--working-directory", required=True)
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--timeout", type=float, required=True)
    parser.add_argument("--image-id", required=True)
    parser.add_argument("--kind", required=True)
    parser.add_argument("--bash", default="/bin/bash")
    parser.add_argument(
        "--host-environment",
        action="store_true",
        help="pass the script this process's whole environment (no sandbox)",
    )
    parser.add_argument(
        "--lifeline-stdin",
        action="store_true",
        help="terminate the script's process group when stdin closes",
    )
    args = parser.parse_args(argv)
    working_directory = Path(args.working_directory)
    state_dir = Path(args.state_dir)
    deadline = time.monotonic() + args.timeout
    environment = host_environment if args.host_environment else setup_environment
    abort = threading.Event()
    if args.lifeline_stdin:
        lifeline = _take_stdin_lifeline()
        threading.Thread(target=_watch_lifeline, args=(lifeline, abort), daemon=True).start()
    previous_sigterm: object = None
    installed_sigterm = False
    if hasattr(signal, "SIGTERM") and threading.current_thread() is threading.main_thread():
        previous_sigterm = signal.signal(signal.SIGTERM, lambda *_: abort.set())
        installed_sigterm = True

    setup_path = working_directory / SETUP_FILE
    if not setup_path.is_file():
        if installed_sigterm:
            signal.signal(signal.SIGTERM, previous_sigterm)  # type: ignore[arg-type]
        _emit("absent", setup_file=SETUP_FILE)
        return 0
    locks = contextlib.ExitStack()
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        try:
            directory_lock = _acquire_locks(
                locks, state_dir, working_directory, deadline, abort=abort
            )
        except _LockTimeout:
            _emit("lock_timeout")
            return EXIT_LOCK_TIMEOUT
        lock_signal = {} if directory_lock else {"directory_lock": False}
        stamp = compute_stamp(working_directory, image_id=args.image_id)
        if read_stamp(state_dir) == stamp:
            _emit("skip", stamp=stamp, **lock_signal)
            return 0
        if conflicts := conflicted_inputs(working_directory):
            _emit("conflicted", conflicts=conflicts, **lock_signal)
            return 0
        _emit("start", stamp=stamp, setup_file=SETUP_FILE, **lock_signal)
        exit_code, duration_ms = run_script(
            working_directory,
            state_dir=state_dir,
            timeout=max(0.0, deadline - time.monotonic()),
            environment=environment(dict(os.environ), kind=args.kind),
            bash=args.bash,
            abort=abort,
        )
        if exit_code == 0:
            # The script may have written manifests itself (npm install
            # creates package-lock.json); stamp what it left behind so the
            # next session skips.
            stamp = compute_stamp(working_directory, image_id=args.image_id)
            _write_stamp(state_dir, stamp, duration_ms=duration_ms)
    except _Aborted:
        _emit("error", message="workspace setup aborted")
        return EXIT_RUNNER_ERROR
    except Exception as exc:  # noqa: BLE001 - reported to the proxy, never raised
        _emit("error", message=f"{type(exc).__name__}: {exc}")
        return EXIT_RUNNER_ERROR
    finally:
        locks.close()
        if installed_sigterm:
            signal.signal(signal.SIGTERM, previous_sigterm)  # type: ignore[arg-type]
    if exit_code is None:
        _emit("timeout", duration_ms=duration_ms)
        return EXIT_TIMEOUT
    _emit("end", exit_code=exit_code, duration_ms=duration_ms, stamp=stamp)
    return 0 if exit_code == 0 else EXIT_SCRIPT_FAILED


if __name__ == "__main__":
    sys.exit(main())
