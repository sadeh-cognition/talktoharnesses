"""Host-side backend selection, split venv installation, and CLI login helpers.

Shared by :class:`~talktoharnesses.remote.local_splits.LocalSplits`,
``talktoharnesses_login``, and :mod:`talktoharnesses.remote.host_info` without
pulling in split supervision or the loopback provider relay.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Literal, TypedDict

from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError

from talktoharnesses.remote.docker_ops import kind_slug
from talktoharnesses.remote.local_environment import env_get, env_path, local_environment

logger = logging.getLogger(__name__)

SandboxBackend = Literal["docker", "none"]
BACKEND_ENV = "TTH_SANDBOX_BACKEND"
STATE_DIR_ENV = "TTH_LOCAL_STATE_DIR"
SOURCES_DIR_ENV = "TTH_LOCAL_SPLITS_DIR"
# The interpreter the split images use too.
SPLIT_PYTHON = "3.12"
# The CLI a kind needs on this machine and the variable that names another one,
# as each split's ``shared/paths.py`` resolves it; the other kinds bring theirs.
LOCAL_PROGRAMS: Mapping[HarnessKind, tuple[str, str]] = {
    HarnessKind.ANTIGRAVITY: ("agy", "TALKTOHARNESSES_ANTIGRAVITY_EXECUTABLE"),
    HarnessKind.CURSOR: ("cursor-agent", "TALKTOHARNESSES_CURSOR_EXECUTABLE"),
    HarnessKind.GROK: ("grok", "TALKTOHARNESSES_GROK_EXECUTABLE"),
    HarnessKind.MUSE: ("muse", "TALKTOHARNESSES_MUSE_EXECUTABLE"),
    HarnessKind.OPENCODE: ("opencode", "TALKTOHARNESSES_OPENCODE_EXECUTABLE"),
    HarnessKind.PRIME_AGENT: ("prime-agent", "TALKTOHARNESSES_PRIME_AGENT_EXECUTABLE"),
}
_ERROR_TAIL_CHARS = 2000


class DetachedPopenOptions(TypedDict, total=False):
    creationflags: int
    start_new_session: bool


def detached_popen_options() -> DetachedPopenOptions:
    """Popen options that keep a console's Ctrl+C, and a console window, away
    from child processes the proxy manages itself."""
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
    return {"start_new_session": True}


def terminate_process_tree(
    process: subprocess.Popen[bytes], *, graceful_timeout: float = 0.0
) -> None:
    """Terminate ``process`` and its detached process group/tree.

    Closes ``process.stdin`` (triggering lifeline teardown for children that
    watch stdin) and, when ``graceful_timeout > 0``, signals ``SIGTERM`` on
    POSIX and waits briefly before force-killing.
    """
    if process.stdin is not None:
        with contextlib.suppress(OSError):
            process.stdin.close()
    if sys.platform == "win32":
        if graceful_timeout > 0 and process.poll() is None:
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                process.wait(timeout=graceful_timeout)
        if process.poll() is None:
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=10.0,
                )
        if process.poll() is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                process.kill()
        return
    if graceful_timeout > 0 and process.poll() is None:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(process.pid, signal.SIGTERM)
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            process.wait(timeout=graceful_timeout)
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(process.pid, signal.SIGKILL)
    if process.poll() is None:
        with contextlib.suppress(ProcessLookupError, OSError):
            process.kill()


@contextlib.contextmanager
def managed_child_process(
    process: subprocess.Popen[bytes],
    *,
    on_spawn: Callable[[subprocess.Popen[bytes]], None] | None = None,
    on_exit: Callable[[subprocess.Popen[bytes]], None] | None = None,
    graceful_timeout: float = 0.0,
) -> Iterator[subprocess.Popen[bytes]]:
    """Track a detached child process and tear it down on any exception."""
    registered = False
    try:
        if on_spawn is not None:
            on_spawn(process)
            registered = True
        yield process
    except BaseException:
        if process.poll() is None:
            terminate_process_tree(process, graceful_timeout=graceful_timeout)
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                process.wait(timeout=5.0)
        raise
    finally:
        if process.stdin is not None:
            with contextlib.suppress(OSError):
                process.stdin.close()
        if registered and on_exit is not None:
            on_exit(process)


def sandbox_backend(environ: Mapping[str, str]) -> SandboxBackend:
    """How this host runs harnesses; Docker sandboxes unless it says otherwise."""
    value = (env_get(environ, BACKEND_ENV) or "").strip().lower()
    if value in ("", "docker"):
        return "docker"
    if value == "none":
        return "none"
    raise ValueError(f"{BACKEND_ENV} must be 'docker' or 'none', not {value!r}")


def missing_program(kind: HarnessKind, environ: Mapping[str, str]) -> str | None:
    """The CLI ``kind`` needs that this machine lacks, or ``None``."""
    program = LOCAL_PROGRAMS.get(kind)
    if program is None:
        return None
    name, variable = program
    override = env_get(environ, variable)
    if override is not None:
        return None if Path(override).is_file() else override
    return None if shutil.which(name, path=env_path(environ)) else name


def default_state_dir(environ: Mapping[str, str]) -> Path:
    configured = (env_get(environ, STATE_DIR_ENV) or "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    if sys.platform == "win32":
        base = (env_get(environ, "LOCALAPPDATA") or "").strip() or "~/AppData/Local"
        return (Path(base).expanduser() / "talktoharnesses" / "local").resolve()
    return Path("~/.local/state/talktoharnesses/local").expanduser().resolve()


def default_sources_dir(environ: Mapping[str, str]) -> Path:
    """The directory holding ``tth-<kind>``: the configured one, else the
    checkout this package runs from."""
    configured = (env_get(environ, SOURCES_DIR_ENV) or "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    import talktoharnesses

    return Path(talktoharnesses.__file__).resolve().parents[2]


def private_directory(state_dir: Path, name: str) -> Path:
    """Blocking; a directory under ``state_dir``, for this user alone."""
    path = state_dir / name
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def split_venv(state_dir: Path, kind: HarnessKind) -> Path:
    return state_dir / "venvs" / kind_slug(kind)


def split_python(state_dir: Path, kind: HarnessKind) -> Path:
    relative = "Scripts/python.exe" if sys.platform == "win32" else "bin/python"
    return split_venv(state_dir, kind) / relative


def split_unavailable(
    kind: HarnessKind, reason: str, message: str, **details: object
) -> DomainError:
    return DomainError(
        ErrorCode.SANDBOX_UNAVAILABLE,
        message,
        details={"kind": kind.value, "reason": reason, **details},
    )


def install_split(
    kind: HarnessKind,
    *,
    state_dir: Path,
    sources_dir: Path,
    environ: Mapping[str, str],
    timeout: float,
    before_spawn: Callable[[], None] | None = None,
    on_spawn: Callable[[subprocess.Popen[bytes]], None] | None = None,
    on_exit: Callable[[subprocess.Popen[bytes]], None] | None = None,
) -> None:
    """Blocking; bring ``kind``'s own environment up to date with its lock file.

    Kept apart from a checkout's ``.venv``, which belongs to its developer.
    """
    source = sources_dir / f"tth-{kind_slug(kind)}"
    if not (source / "pyproject.toml").is_file():
        raise split_unavailable(
            kind,
            "sources_missing",
            f"no sources for {kind.value} under {sources_dir}; set {SOURCES_DIR_ENV} "
            "to a TalkToHarnesses checkout",
        )
    uv = shutil.which("uv", path=env_path(environ))
    if uv is None:
        raise split_unavailable(
            kind,
            "uv_missing",
            "uv is not on PATH; it installs the harness services "
            "(https://docs.astral.sh/uv/getting-started/installation/)",
        )
    if before_spawn is not None:
        before_spawn()
    private_directory(state_dir, "venvs")
    command = [uv, "sync", "--frozen", "--no-dev", "--python", SPLIT_PYTHON]
    environment = local_environment(environ)
    environment["UV_PROJECT_ENVIRONMENT"] = str(split_venv(state_dir, kind))
    install = subprocess.Popen(
        [*command, "--project", str(source)],
        cwd=state_dir,
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        **detached_popen_options(),
    )
    with managed_child_process(install, on_spawn=on_spawn, on_exit=on_exit):
        try:
            written, _ = install.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            terminate_process_tree(install)
            install.communicate()
            raise split_unavailable(
                kind, "install_timeout", f"installing the {kind.value} harness service timed out"
            ) from None
    if install.returncode != 0:
        output = written.decode("utf-8", errors="replace")[-_ERROR_TAIL_CHARS:].strip()
        logger.warning("installing the %s split failed: %s", kind.value, output)
        raise split_unavailable(
            kind,
            "install_failed",
            f"installing the {kind.value} harness service failed",
            output=output,
        )


def login_command(
    kind: HarnessKind,
    *,
    environ: Mapping[str, str] | None = None,
    state_dir: Path | None = None,
    sources_dir: Path | None = None,
    timeout: float = 600.0,
) -> tuple[list[str], dict[str, str]]:
    """Blocking; the command that signs the user in to ``kind`` with its own
    CLI, on the terminal it is run in, and the environment it needs."""
    if kind is HarnessKind.HARNESS:
        raise split_unavailable(
            kind, "no_login", "the built-in harness has model providers, not a login"
        )
    env = os.environ if environ is None else environ
    resolved_state = state_dir or default_state_dir(env)
    resolved_sources = sources_dir or default_sources_dir(env)
    install_split(
        kind,
        state_dir=resolved_state,
        sources_dir=resolved_sources,
        environ=env,
        timeout=timeout,
    )
    return [str(split_python(resolved_state, kind)), "-m", f"tth_{kind.value}.login"], (
        local_environment(env)
    )
