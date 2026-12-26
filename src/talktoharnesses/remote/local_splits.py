"""Run harness splits without a sandbox (``TTH_SANDBOX_BACKEND=none``).

Every kind's split is one ordinary process of the proxy's user on loopback,
started on first use from the kind's sources, with the CLIs and logins that
user already has. Nothing isolates it: no Docker, gateway, egress rules, mount
rules, credential handles or resource limits. An operator chooses this for the
whole host, and a harness that asks for a sandbox policy is refused rather
than run without the protection it names.

A split ends with the proxy (see :mod:`talktoharnesses.remote.local_split_runner`),
so unlike a container's it does not carry a running turn over a proxy restart.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import os
import secrets
import shutil
import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Literal, TypedDict

import httpx
from tth_types.credentials import CredentialStatus
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.harness import HarnessConfiguration
from tth_types.sandbox import SandboxStatus

from talktoharnesses.remote import local_split_runner, sandbox_workspace, workspace_runner
from talktoharnesses.remote.credential_status import credential_statuses, harness_provider_status
from talktoharnesses.remote.local_environment import (
    BASH_ENV,
    find_bash,
    local_environment,
    put_first_on_path,
)
from talktoharnesses.remote.managed_logins import login_dir_from_env
from talktoharnesses.remote.provider_relay import LoopbackProviderRelay
from talktoharnesses.remote.sandbox import SPLIT_ADAPTER_FACTORY_ENV, SandboxConfig, SplitEndpoint
from talktoharnesses.remote.sandbox_mounts import MountedPath
from talktoharnesses.remote.sandbox_sessions import health_field
from talktoharnesses.remote.sandbox_workspace import (
    WorkspaceSetupFailed,
    WorkspaceSetupOutcome,
    WorkspaceSetupStarted,
)
from talktoharnesses.remote.workspace_preparation import WorkspacePreparation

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
_LOG_ROTATE_BYTES = 10 * 1024 * 1024
_ERROR_TAIL_CHARS = 2000
# Headroom over the runner's own shutdown grace before its tree is killed.
_STOP_SECONDS = local_split_runner.SHUTDOWN_GRACE_SECONDS + 4.0
# How long a running split may miss its health checks before it is replaced.
_BUSY_SECONDS = 30.0


def sandbox_backend(environ: Mapping[str, str]) -> SandboxBackend:
    """How this host runs harnesses; Docker sandboxes unless it says otherwise."""
    value = environ.get(BACKEND_ENV, "").strip().lower()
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
    override = environ.get(variable)
    if override is not None:
        return None if Path(override).is_file() else override
    return None if shutil.which(name, path=environ.get("PATH")) else name


def default_state_dir(environ: Mapping[str, str]) -> Path:
    configured = environ.get(STATE_DIR_ENV, "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    if sys.platform == "win32":
        base = environ.get("LOCALAPPDATA", "").strip() or "~/AppData/Local"
        return (Path(base).expanduser() / "talktoharnesses" / "local").resolve()
    return Path("~/.local/state/talktoharnesses/local").expanduser().resolve()


def default_sources_dir(environ: Mapping[str, str]) -> Path:
    """The directory holding ``tth-<kind>``: the configured one, else the
    checkout this package runs from."""
    configured = environ.get(SOURCES_DIR_ENV, "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    import talktoharnesses

    return Path(talktoharnesses.__file__).resolve().parents[2]


def _provider_dir(environ: Mapping[str, str], state_dir: Path) -> str:
    """Where ``tth-harness`` providers are kept: with the sandboxes' own, so
    turning sandboxes off or on keeps them. Windows, which never had any, sets
    ``HOME`` in some shells only and so needs one place that never moves."""
    if sys.platform == "win32":
        environ = {name: value for name, value in environ.items() if name.upper() != "HOME"}
    return login_dir_from_env(environ) or str(state_dir / "logins")


def _slug(kind: HarnessKind) -> str:
    return kind.value.replace("_", "-")


def _unavailable(kind: HarnessKind, reason: str, message: str, **details: object) -> DomainError:
    return DomainError(
        ErrorCode.SANDBOX_UNAVAILABLE,
        message,
        details={"kind": kind.value, "reason": reason, **details},
    )


def _tail(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[-_ERROR_TAIL_CHARS:].strip()
    except OSError:
        return ""


def _retrieve_outcome(task: asyncio.Task[SplitEndpoint]) -> None:
    if not task.cancelled():
        task.exception()


class _Detached(TypedDict, total=False):
    creationflags: int
    start_new_session: bool


def _detached() -> _Detached:
    """Popen options that keep a console's Ctrl+C, and a console window, away
    from the split: the proxy stops it itself."""
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
    return {"start_new_session": True}


@dataclass(slots=True)
class _Split:
    """One kind's process, and what stays the same when it is started again:
    adapters keep the endpoint they resolved."""

    token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    port: int = 0
    process: subprocess.Popen[bytes] | None = None
    starting: asyncio.Task[SplitEndpoint] | None = None
    installed: bool = False

    @property
    def endpoint(self) -> SplitEndpoint:
        return SplitEndpoint(
            base_url=f"http://{local_split_runner.HOST}:{self.port}", token=self.token
        )

    @property
    def running(self) -> bool:
        return self.process is not None and self.process.poll() is None


class LocalSplits:
    """Starts, checks and stops one local split process per harness kind.

    Resolves endpoints and runs workspace setup for ``RemoteHarnessAdapter``,
    as a ``SandboxManager`` does for containers.
    """

    def __init__(
        self,
        config: SandboxConfig,
        *,
        environ: Mapping[str, str] | None = None,
        state_dir: Path | None = None,
        sources_dir: Path | None = None,
    ) -> None:
        # Logins are the ones each CLI keeps itself; the files and the login
        # directory a sandbox would be given play no part.
        self.config = config.model_copy(update={"auth_files": {}, "login_dir": None})
        self._environ = os.environ if environ is None else environ
        self.state_dir = state_dir or default_state_dir(self._environ)
        self.sources_dir = sources_dir or default_sources_dir(self._environ)
        self.provider_config = config.model_copy(
            update={"login_dir": _provider_dir(self._environ, self.state_dir)}
        )
        self._provider_relay = LoopbackProviderRelay(self.provider_config)
        self._splits: dict[HarnessKind, _Split] = {}
        self._installs: set[subprocess.Popen[bytes]] = set()
        self._closing = False
        self._workspace_preparation = WorkspacePreparation(
            resolve=lambda _kind, path: MountedPath(host=Path(path), sandbox=path),
            writable=lambda _path: True,
            run=self._run_workspace_setup,
            timeout=config.workspace_setup_timeout,
        )

    # ------------------------------------------------------------------
    # What RemoteHarnessAdapter asks for
    # ------------------------------------------------------------------

    async def endpoint(
        self, kind: HarnessKind, required_paths: tuple[str, ...] = ()
    ) -> SplitEndpoint:
        """The kind's healthy split, starting it when it does not run."""
        del required_paths  # every path of the user's is reachable
        task = await self._start(kind)
        if task is None:
            return self._splits[kind].endpoint
        try:
            return await asyncio.wait_for(asyncio.shield(task), self.config.prepare_grace)
        except TimeoutError:
            raise DomainError(
                ErrorCode.SANDBOX_PREPARING,
                f"the {kind.value} harness service is being installed",
                details={"kind": kind.value},
            ) from None

    async def running_endpoint(self, kind: HarnessKind) -> SplitEndpoint | None:
        """The kind's endpoint if its split runs and answers; starts nothing."""
        split = self._splits.get(kind)
        if split is None or not split.running or split.port == 0:
            return None
        return split.endpoint if await self._sessions(kind, split) is not None else None

    async def prepare_workspace(
        self,
        kind: HarnessKind,
        working_directory: str,
        *,
        redaction_patterns: tuple[str, ...] = (),
        on_started: Callable[[WorkspaceSetupStarted], None] | None = None,
    ) -> WorkspaceSetupOutcome | None:
        if not self.config.workspace_setup_enabled:
            return None
        return await self._workspace_preparation.prepare(
            kind, working_directory, redaction_patterns=redaction_patterns, on_started=on_started
        )

    # ------------------------------------------------------------------
    # What TalkToHarnessesService asks for
    # ------------------------------------------------------------------

    async def status(self, configuration: HarnessConfiguration) -> SandboxStatus:
        del configuration
        return SandboxStatus(state="unsandboxed")

    async def prepare(self, configuration: HarnessConfiguration) -> SandboxStatus:
        """Begin starting the kind's split, as its first use would."""
        await self._start(configuration.kind)
        return await self.status(configuration)

    async def stop(self, configuration: HarnessConfiguration) -> bool:
        """Stop the kind's split now, unless it holds any session."""
        split = self._splits.get(configuration.kind)
        if split is None or not split.running or split.starting is not None:
            return False
        if await self._sessions(configuration.kind, split):
            return False
        await asyncio.to_thread(self._end, split)
        return True

    async def credentials(self) -> tuple[CredentialStatus, ...]:
        """Every kind's credential as its CLI finds it: its own login under the
        user's home, or an API key in the proxy's environment."""
        environ = {name: value for name, value in self._environ.items() if "_AUTH_FILE" not in name}
        if sys.platform == "win32" or not environ.get("HOME", "").strip():
            # Windows CLIs look under the profile directory, whatever HOME says.
            environ["HOME"] = str(Path.home())

        def read() -> tuple[CredentialStatus, ...]:
            return tuple(
                harness_provider_status(self.provider_config, environ)
                if status.kind is HarnessKind.HARNESS
                else status
                for status in credential_statuses(self.config, environ)
            )

        return await asyncio.to_thread(read)

    def login_command(self, kind: HarnessKind) -> tuple[list[str], dict[str, str]]:
        """Blocking; the command that signs the user in to ``kind`` with its own
        CLI, on the terminal it is run in, and the environment it needs."""
        if kind is HarnessKind.HARNESS:
            raise _unavailable(
                kind, "no_login", "the built-in harness has model providers, not a login"
            )
        self._install(kind)
        environment = local_environment(self._environ)
        return [str(self._python(kind)), "-m", f"tth_{kind.value}.login"], environment

    async def shutdown(self) -> None:
        """Stop every split; call once their sessions have been closed."""
        self._closing = True
        for install in tuple(self._installs):
            install.kill()
        for split in self._splits.values():
            if split.starting is not None:
                split.starting.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await split.starting
        await asyncio.gather(
            *(asyncio.to_thread(self._end, split) for split in self._splits.values())
        )
        await asyncio.to_thread(self._provider_relay.stop)

    # ------------------------------------------------------------------
    # Starting
    # ------------------------------------------------------------------

    async def _start(self, kind: HarnessKind) -> asyncio.Task[SplitEndpoint] | None:
        """The task starting the kind's split, or ``None`` when it answers."""
        if self._closing:
            raise _unavailable(kind, "shutting_down", "TalkToHarnesses is shutting down")
        split = self._splits.setdefault(kind, _Split())
        if (
            split.starting is None
            and split.running
            and await self._sessions(kind, split) is not None
        ):
            return None
        # No await from here on: concurrent callers share one start.
        if split.starting is None:
            # A fresh context, as in SandboxManager: the request that starts
            # the split is answered long before a first installation ends.
            split.starting = asyncio.create_task(
                self._bring_up(kind, split), context=contextvars.Context()
            )
            split.starting.add_done_callback(_retrieve_outcome)
        return split.starting

    async def _bring_up(self, kind: HarnessKind, split: _Split) -> SplitEndpoint:
        try:
            if split.running and await self._answers_again(kind, split):
                return split.endpoint
            # A split that keeps running without answering is replaced.
            await asyncio.to_thread(self._end, split)
            if not split.installed:
                await asyncio.to_thread(self._install, kind)
                split.installed = True
            port_file = self._directory("run") / f"{_slug(kind)}.port"
            await asyncio.to_thread(self._launch, kind, split, port_file)
            try:
                await self._wait_ready(kind, split, port_file)
            except BaseException:
                await asyncio.to_thread(self._end, split)
                raise
            logger.info("local split for %s serves at %s", kind.value, split.endpoint.base_url)
            return split.endpoint
        finally:
            split.starting = None

    async def _answers_again(self, kind: HarnessKind, split: _Split) -> bool:
        """Whether a running split that missed a health check was only busy:
        replacing it would end the turns it runs."""
        deadline = asyncio.get_running_loop().time() + _BUSY_SECONDS
        while split.running and asyncio.get_running_loop().time() < deadline:
            if await self._sessions(kind, split) is not None:
                return True
            await asyncio.sleep(self.config.health_poll_interval)
        return False

    def _directory(self, name: str) -> Path:
        """Blocking; a directory of the state directory, for this user alone."""
        path = self.state_dir / name
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        return path

    def _venv(self, kind: HarnessKind) -> Path:
        return self.state_dir / "venvs" / _slug(kind)

    def _python(self, kind: HarnessKind) -> Path:
        relative = "Scripts/python.exe" if sys.platform == "win32" else "bin/python"
        return self._venv(kind) / relative

    def _install(self, kind: HarnessKind) -> None:
        """Blocking; bring the kind's own environment up to date with its lock file.

        Kept apart from a checkout's ``.venv``, which belongs to its developer.
        """
        source = self.sources_dir / f"tth-{_slug(kind)}"
        if not (source / "pyproject.toml").is_file():
            raise _unavailable(
                kind,
                "sources_missing",
                f"no sources for {kind.value} under {self.sources_dir}; set {SOURCES_DIR_ENV} "
                "to a TalkToHarnesses checkout",
            )
        uv = shutil.which("uv")
        if uv is None:
            raise _unavailable(
                kind,
                "uv_missing",
                "uv is not on PATH; it installs the harness services "
                "(https://docs.astral.sh/uv/getting-started/installation/)",
            )
        self._directory("venvs")
        command = [uv, "sync", "--frozen", "--no-dev", "--python", SPLIT_PYTHON]
        environment = local_environment(self._environ)
        environment["UV_PROJECT_ENVIRONMENT"] = str(self._venv(kind))
        install = subprocess.Popen(
            [*command, "--project", str(source)],
            cwd=self.state_dir,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            **_detached(),
        )
        self._installs.add(install)
        try:
            written, _ = install.communicate(timeout=self.config.build_timeout)
        except subprocess.TimeoutExpired:
            install.kill()
            install.communicate()
            raise _unavailable(
                kind, "install_timeout", f"installing the {kind.value} harness service timed out"
            ) from None
        finally:
            self._installs.discard(install)
        if install.returncode != 0:
            output = written.decode("utf-8", errors="replace")[-_ERROR_TAIL_CHARS:].strip()
            logger.warning("installing the %s split failed: %s", kind.value, output)
            raise _unavailable(
                kind,
                "install_failed",
                f"installing the {kind.value} harness service failed",
                output=output,
            )

    def _environment(self, kind: HarnessKind, split: _Split) -> dict[str, str]:
        api_keys = tuple(
            name
            for name in self.config.env_passthrough.get(kind, ())
            if name != SPLIT_ADAPTER_FACTORY_ENV
        )
        environment = local_environment(self._environ, api_keys)
        environment |= {
            "TTH_SPLIT_TOKEN": split.token,
            "PYTHONUNBUFFERED": "1",
            # Windows' legacy code page cannot print what harnesses write.
            "PYTHONIOENCODING": "utf-8",
        }
        factory = self.config.split_adapter_factory(kind, self._environ)
        if factory is not None:
            environment[SPLIT_ADAPTER_FACTORY_ENV] = factory
        bash = find_bash(self._environ)
        if bash is not None and sys.platform == "win32":
            # An agent's ``bash script.sh`` must not start WSL's, which Windows
            # puts on PATH and which runs the script in another system.
            put_first_on_path(environment, Path(bash).parent)
        if kind is HarnessKind.HARNESS:
            environment["TTH_PROVIDER_GATEWAY_URL"] = self._provider_relay.ensure()
            if bash is not None:
                environment[BASH_ENV] = bash
        return environment

    def _log_file(self, kind: HarnessKind) -> Path:
        return self.state_dir / "logs" / f"{_slug(kind)}.log"

    def _open_log(self, kind: HarnessKind) -> IO[bytes]:
        self._directory("logs")
        path = self._log_file(kind)
        with contextlib.suppress(OSError):
            if path.stat().st_size > _LOG_ROTATE_BYTES:
                os.replace(path, path.with_name(path.name + ".1"))
        return path.open("ab")

    def _launch(self, kind: HarnessKind, split: _Split, port_file: Path) -> None:
        """Blocking; start the runner, whose stdin pipe is the split's lifeline."""
        port_file.unlink(missing_ok=True)
        command = [
            str(self._python(kind)),
            # Its own directory holds this package's modules, not the split's.
            "-P",
            local_split_runner.__file__,
            "--app",
            f"tth_{kind.value}.asgi:application",
            "--port-file",
            str(port_file),
            "--port",
            str(split.port),
        ]
        with self._open_log(kind) as log:
            try:
                split.process = subprocess.Popen(
                    command,
                    cwd=self.state_dir,
                    env=self._environment(kind, split),
                    stdin=subprocess.PIPE,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    **_detached(),
                )
            except OSError as exc:
                # Installed once, and gone since: install it again next time.
                split.installed = False
                raise _unavailable(
                    kind, "start_failed", f"could not start the {kind.value} harness service: {exc}"
                ) from exc

    async def _wait_ready(self, kind: HarnessKind, split: _Split, port_file: Path) -> None:
        deadline = asyncio.get_running_loop().time() + self.config.health_timeout
        published = False
        while asyncio.get_running_loop().time() < deadline:
            if not split.running:
                raise _unavailable(
                    kind,
                    "exited",
                    f"the {kind.value} harness service stopped while starting; "
                    f"see {self._log_file(kind)}",
                    output=await asyncio.to_thread(_tail, self._log_file(kind)),
                )
            if not published and await asyncio.to_thread(port_file.is_file):
                split.port = int(await asyncio.to_thread(port_file.read_text, encoding="ascii"))
                published = True
            if published and await self._sessions(kind, split) is not None:
                return
            await asyncio.sleep(min(0.1, self.config.health_poll_interval))
        raise _unavailable(
            kind,
            "health_timeout",
            f"the {kind.value} harness service did not become healthy; see {self._log_file(kind)}",
        )

    async def _sessions(self, kind: HarnessKind, split: _Split) -> int | None:
        """How many sessions the split holds; ``None`` when it does not answer
        as this kind."""
        try:
            # Loopback only, whatever proxy the environment names.
            async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
                response = await client.get(f"{split.endpoint.base_url}/v1/health")
        except httpx.HTTPError:
            return None
        if response.status_code != 200 or health_field(response.content, "kind") != kind.value:
            return None
        sessions = health_field(response.content, "sessions")
        return sessions if isinstance(sessions, int) else 0

    def _end(self, split: _Split) -> None:
        """Blocking; close the split's lifeline, then kill what outstays it."""
        process = split.process
        if process is None:
            return
        if process.stdin is not None:
            with contextlib.suppress(OSError):
                process.stdin.close()
        try:
            process.wait(_STOP_SECONDS)
        except subprocess.TimeoutExpired:
            logger.warning("local split pid=%s ignored its shutdown; killing it", process.pid)
            if sys.platform == "win32":
                # Its Job Object takes the descendants with it.
                process.kill()
            else:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        split.process = None

    # ------------------------------------------------------------------
    # Workspace setup
    # ------------------------------------------------------------------

    def _run_workspace_setup(
        self,
        kind: HarnessKind,
        working_directory: str,
        *,
        timeout: float,
        redaction_patterns: tuple[str, ...],
        on_started: Callable[[WorkspaceSetupStarted], None],
    ) -> WorkspaceSetupOutcome:
        """Blocking; run the directory's setup script as the proxy's user.

        Every kind shares one environment here, so they share one stamp per
        directory too: whichever starts there first sets it up for all.
        """
        report = sandbox_workspace.SetupReport(
            place="this host",
            kind=kind,
            working_directory=working_directory,
            timeout=timeout,
            redaction_patterns=redaction_patterns,
            on_started=on_started,
        )

        def refused(message: str) -> WorkspaceSetupFailed:
            return WorkspaceSetupFailed(
                "runner_error", kind=kind, working_directory=working_directory, message=message
            )

        bash = find_bash(self._environ)
        if bash is None:
            raise refused(
                f"{sandbox_workspace.SETUP_FILE} needs bash"
                + (": install Git for Windows, " if sys.platform == "win32" else ": install it, ")
                + "or set TTH_LOCAL_BASH to it"
            )
        state = self._directory("workspaces") / sandbox_workspace.workspace_key(
            os.path.normcase(working_directory)
        )
        command = [
            sys.executable,
            "-P",
            workspace_runner.__file__,
            "--working-directory",
            working_directory,
            "--state-dir",
            str(state),
            "--timeout",
            str(timeout),
            "--image-id",
            f"local-{sys.platform}",
            "--kind",
            kind.value,
            "--bash",
            bash,
            "--host-environment",
        ]
        try:
            process = subprocess.Popen(
                command,
                cwd=self.state_dir,
                env=local_environment(self._environ),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **_detached(),
            )
        except OSError as exc:
            raise refused(f"workspace setup could not run: {exc}") from exc
        assert process.stdout is not None and process.stderr is not None
        output = threading.Thread(
            target=_pump, args=(process.stdout, report.feed_output), daemon=True
        )
        output.start()
        _pump(process.stderr, report.feed_phases)
        exit_status = process.wait()
        output.join(timeout=workspace_runner.TERMINATE_GRACE_SECONDS)
        return report.outcome(exit_status)


def _pump(stream: IO[bytes], feed: Callable[[bytes], None]) -> None:
    """Blocking; hand ``stream`` over in chunks as they arrive."""
    descriptor = stream.fileno()
    while chunk := os.read(descriptor, 4096):
        feed(chunk)
    stream.close()
