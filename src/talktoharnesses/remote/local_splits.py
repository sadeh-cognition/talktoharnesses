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
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO

import httpx
from tth_types.credentials import CredentialStatus
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.harness import HarnessConfiguration
from tth_types.sandbox import SandboxStatus

from talktoharnesses.remote import local_split_runner, local_venv, sandbox_workspace
from talktoharnesses.remote.credential_status import credential_statuses
from talktoharnesses.remote.docker_ops import kind_slug
from talktoharnesses.remote.local_environment import (
    BASH_ENV,
    find_bash,
    local_environment,
    put_first_on_path,
)
from talktoharnesses.remote.local_venv import (
    BACKEND_ENV,
    LOCAL_PROGRAMS,
    SOURCES_DIR_ENV,
    SPLIT_PYTHON,
    STATE_DIR_ENV,
    SandboxBackend,
    default_sources_dir,
    default_state_dir,
    detached_popen_options,
    missing_program,
    private_directory,
    sandbox_backend,
    split_unavailable,
    terminate_process_tree,
)
from talktoharnesses.remote.managed_logins import login_dir_from_env
from talktoharnesses.remote.provider_relay import LoopbackProviderRelay, ProviderRelayClosedError
from talktoharnesses.remote.sandbox import SPLIT_ADAPTER_FACTORY_ENV, SandboxConfig, SplitEndpoint
from talktoharnesses.remote.sandbox_mounts import MountedPath
from talktoharnesses.remote.sandbox_sessions import health_field
from talktoharnesses.remote.sandbox_workspace import (
    WorkspaceSetupOutcome,
    WorkspaceSetupStarted,
)
from talktoharnesses.remote.workspace_preparation import WorkspacePreparation

__all__ = [
    "BACKEND_ENV",
    "LOCAL_PROGRAMS",
    "SOURCES_DIR_ENV",
    "SPLIT_PYTHON",
    "STATE_DIR_ENV",
    "LocalSplits",
    "SandboxBackend",
    "default_sources_dir",
    "default_state_dir",
    "missing_program",
    "sandbox_backend",
]

logger = logging.getLogger(__name__)

_LOG_ROTATE_BYTES = 10 * 1024 * 1024
_ERROR_TAIL_CHARS = 2000
# Headroom over the runner's own shutdown grace before its tree is killed.
_STOP_SECONDS = local_split_runner.SHUTDOWN_GRACE_SECONDS + 4.0
# How long a running split may miss its health checks before it is replaced.
_BUSY_SECONDS = 30.0


def _provider_dir(environ: Mapping[str, str], state_dir: Path) -> str:
    """Where ``tth-harness`` providers are kept: with the sandboxes' own, so
    turning sandboxes off or on keeps them. Windows, which never had any, sets
    ``HOME`` in some shells only and so needs one place that never moves."""
    if sys.platform == "win32":
        environ = {name: value for name, value in environ.items() if name.upper() != "HOME"}
    return login_dir_from_env(environ) or str(state_dir / "logins")


def _tail(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[-_ERROR_TAIL_CHARS:].strip()
    except OSError:
        return ""


def _retrieve_outcome(task: asyncio.Task[SplitEndpoint]) -> None:
    if not task.cancelled() and (error := task.exception()) is not None:
        logger.info("local split startup failed: %r", error)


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
        process = self.process
        return process is not None and process.poll() is None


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
        self._environ = os.environ if environ is None else environ
        self.state_dir = state_dir or default_state_dir(self._environ)
        self.sources_dir = sources_dir or default_sources_dir(self._environ)
        # Logins are the ones each CLI keeps itself; only tth-harness's provider
        # configs use ``login_dir``.
        self.config = config.model_copy(
            update={"auth_files": {}, "login_dir": _provider_dir(self._environ, self.state_dir)}
        )
        self._provider_relay = LoopbackProviderRelay(self.config, environ=environ)
        self._splits: dict[HarnessKind, _Split] = {}
        self._locks: dict[HarnessKind, asyncio.Lock] = {}
        self._state_lock = threading.Lock()
        self._launch_condition = threading.Condition(self._state_lock)
        self._active_launches = 0
        self._active_children: set[subprocess.Popen[bytes]] = set()
        self._closing = False
        self._workspace_preparation = WorkspacePreparation(
            resolve=lambda _kind, path: MountedPath(host=Path(path), sandbox=path),
            writable=lambda _path: True,
            run=self._run_workspace_setup,
            timeout=config.workspace_setup_timeout,
        )

    @property
    def provider_config(self) -> SandboxConfig:
        """The provider configuration shared with ``HostProviderConfigs``."""
        return self.config

    def _lock_for(self, kind: HarnessKind) -> asyncio.Lock:
        lock = self._locks.get(kind)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[kind] = lock
        return lock

    def _is_closing(self) -> bool:
        with self._state_lock:
            return self._closing

    def _ensure_not_closing(self, kind: HarnessKind) -> None:
        if self._is_closing():
            raise split_unavailable(kind, "shutting_down", "TalkToHarnesses is shutting down")

    def _register_child(self, kind: HarnessKind, process: subprocess.Popen[bytes]) -> None:
        with self._state_lock:
            if self._closing:
                raise split_unavailable(kind, "shutting_down", "TalkToHarnesses is shutting down")
            self._active_children.add(process)

    def _unregister_child(self, process: subprocess.Popen[bytes]) -> None:
        with self._state_lock:
            self._active_children.discard(process)

    def _refuse_scoped_configuration(self, configuration: HarnessConfiguration) -> None:
        if configuration.isolation_key is not None:
            raise DomainError(ErrorCode.INVALID_STATE, "Sandbox isolation is not configured.")
        if configuration.sandbox_policy is not None:
            raise DomainError(
                ErrorCode.INVALID_STATE,
                "This host runs harnesses without a sandbox, so it cannot apply a "
                "sandbox policy. Create the harness without one.",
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

    async def running_endpoint(
        self, configuration: HarnessConfiguration, *, require_ready: bool = True
    ) -> SplitEndpoint | None:
        """The kind's endpoint if its split runs and answers; starts nothing."""
        del require_ready
        self._refuse_scoped_configuration(configuration)
        kind = configuration.kind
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
        self._refuse_scoped_configuration(configuration)
        await self._start(configuration.kind)
        return await self.status(configuration)

    async def stop(self, configuration: HarnessConfiguration) -> bool:
        """Stop the kind's split now, unless it holds any session."""
        kind = configuration.kind
        async with self._lock_for(kind):
            split = self._splits.get(kind)
            if split is None or not split.running or split.starting is not None:
                return False
            if await self._sessions(kind, split):
                return False
            await asyncio.to_thread(self._end, split)
            return True

    async def credentials(self) -> tuple[CredentialStatus, ...]:
        """Every kind's credential as its CLI finds it: its own login under the
        user's home, or an API key in the proxy's environment."""
        return await asyncio.to_thread(
            credential_statuses,
            self.config,
            self._environ,
            ignore_sandbox_auth_overrides=True,
        )

    def _terminate_active_children(self, children: tuple[subprocess.Popen[bytes], ...]) -> None:
        for child in children:
            terminate_process_tree(child, graceful_timeout=3.0)

    def _wait_for_inflight_launches(self) -> None:
        with self._state_lock:
            while self._active_launches > 0:
                self._launch_condition.wait()

    async def shutdown(self) -> None:
        """Stop every split; call once their sessions have been closed."""
        with self._state_lock:
            self._closing = True
            active_children = tuple(self._active_children)
        # Close the loopback provider relay immediately so in-flight _launch
        # threads cannot bind a new socket or spawn a daemon server thread.
        await asyncio.to_thread(self._provider_relay.stop)
        if active_children:
            await asyncio.to_thread(self._terminate_active_children, active_children)
        kinds = tuple(set(self._splits) | set(self._locks))
        for kind in kinds:
            split = self._splits.get(kind)
            if split is not None and split.starting is not None:
                split.starting.cancel()
        for kind in kinds:
            split = self._splits.get(kind)
            if split is not None and split.starting is not None:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await split.starting
        await asyncio.to_thread(self._wait_for_inflight_launches)

        async def _stop_kind(kind: HarnessKind) -> None:
            async with self._lock_for(kind):
                split = self._splits.get(kind)
                if split is not None:
                    await asyncio.to_thread(self._end, split)

        await asyncio.gather(*(_stop_kind(kind) for kind in kinds))
        await asyncio.to_thread(self._provider_relay.stop)

    # ------------------------------------------------------------------
    # Starting
    # ------------------------------------------------------------------

    async def _start(self, kind: HarnessKind) -> asyncio.Task[SplitEndpoint] | None:
        """The task starting the kind's split, or ``None`` when it answers."""
        async with self._lock_for(kind):
            self._ensure_not_closing(kind)
            split = self._splits.setdefault(kind, _Split())
            if split.starting is not None:
                return split.starting
            if split.running and await self._sessions(kind, split) is not None:
                self._ensure_not_closing(kind)
                return None
            self._ensure_not_closing(kind)
            # A fresh context, as in SandboxManager: the request that starts
            # the split is answered long before a first installation ends.
            split.starting = asyncio.create_task(
                self._bring_up(kind, split), context=contextvars.Context()
            )
            split.starting.add_done_callback(_retrieve_outcome)
            return split.starting

    async def _bring_up(self, kind: HarnessKind, split: _Split) -> SplitEndpoint:
        try:
            self._ensure_not_closing(kind)
            if split.running and await self._answers_again(kind, split):
                self._ensure_not_closing(kind)
                return split.endpoint
            # A split that keeps running without answering is replaced.
            await asyncio.to_thread(self._end, split)
            self._ensure_not_closing(kind)
            if not split.installed:
                await asyncio.to_thread(self._install, kind)
                split.installed = True
            self._ensure_not_closing(kind)
            port_file = self._directory("run") / f"{kind_slug(kind)}.port"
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
            if self._is_closing():
                return False
            if await self._sessions(kind, split) is not None:
                return True
            await asyncio.sleep(self.config.health_poll_interval)
        return False

    def _directory(self, name: str) -> Path:
        return private_directory(self.state_dir, name)

    def _python(self, kind: HarnessKind) -> Path:
        return local_venv.split_python(self.state_dir, kind)

    def _install(self, kind: HarnessKind) -> None:
        local_venv.install_split(
            kind,
            state_dir=self.state_dir,
            sources_dir=self.sources_dir,
            environ=self._environ,
            timeout=self.config.build_timeout,
            before_spawn=lambda: self._ensure_not_closing(kind),
            on_spawn=lambda process: self._register_child(kind, process),
            on_exit=self._unregister_child,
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
            try:
                environment["TTH_PROVIDER_GATEWAY_URL"] = self._provider_relay.ensure()
            except ProviderRelayClosedError:
                raise split_unavailable(
                    kind, "shutting_down", "TalkToHarnesses is shutting down"
                ) from None
            if bash is not None:
                environment[BASH_ENV] = bash
        return environment

    def _log_file(self, kind: HarnessKind) -> Path:
        return self.state_dir / "logs" / f"{kind_slug(kind)}.log"

    def _open_log(self, kind: HarnessKind) -> IO[bytes]:
        self._directory("logs")
        path = self._log_file(kind)
        with contextlib.suppress(OSError):
            if path.stat().st_size > _LOG_ROTATE_BYTES:
                os.replace(path, path.with_name(path.name + ".1"))
        return path.open("ab")

    def _launch(self, kind: HarnessKind, split: _Split, port_file: Path) -> None:
        """Blocking; start the runner, whose stdin pipe is the split's lifeline."""
        with self._state_lock:
            if self._closing:
                raise split_unavailable(kind, "shutting_down", "TalkToHarnesses is shutting down")
            self._active_launches += 1
        try:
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
            environment = self._environment(kind, split)
            with self._open_log(kind) as log:
                try:
                    process = subprocess.Popen(
                        command,
                        cwd=self.state_dir,
                        env=environment,
                        stdin=subprocess.PIPE,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        **detached_popen_options(),
                    )
                except OSError as exc:
                    # Installed once, and gone since: install it again next time.
                    split.installed = False
                    raise split_unavailable(
                        kind,
                        "start_failed",
                        f"could not start the {kind.value} harness service: {exc}",
                    ) from exc
            with self._state_lock:
                if self._closing:
                    aborted = True
                else:
                    split.process = process
                    aborted = False
            if aborted:
                self._terminate_split_process(process)
                raise split_unavailable(kind, "shutting_down", "TalkToHarnesses is shutting down")
        finally:
            with self._state_lock:
                self._active_launches -= 1
                if self._active_launches == 0:
                    self._launch_condition.notify_all()

    async def _wait_ready(self, kind: HarnessKind, split: _Split, port_file: Path) -> None:
        deadline = asyncio.get_running_loop().time() + self.config.health_timeout
        published = False
        while asyncio.get_running_loop().time() < deadline:
            self._ensure_not_closing(kind)
            if not split.running:
                raise split_unavailable(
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
        raise split_unavailable(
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

    def _terminate_split_process(self, process: subprocess.Popen[bytes]) -> None:
        if process.stdin is not None:
            with contextlib.suppress(OSError):
                process.stdin.close()
        try:
            process.wait(_STOP_SECONDS)
        except subprocess.TimeoutExpired:
            logger.warning("local split pid=%s ignored its shutdown; killing it", process.pid)
            terminate_process_tree(process)
            process.wait()

    def _end(self, split: _Split) -> None:
        """Blocking; close the split's lifeline, then kill what outstays it."""
        with self._state_lock:
            process = split.process
            split.process = None
        if process is None:
            return
        self._terminate_split_process(process)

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
        return sandbox_workspace.run_local_setup(
            state_dir=self.state_dir,
            environ=self._environ,
            kind=kind,
            working_directory=working_directory,
            timeout=timeout,
            redaction_patterns=redaction_patterns,
            on_started=on_started,
            before_spawn=lambda: self._ensure_not_closing(kind),
            on_spawn=lambda process: self._register_child(kind, process),
            on_exit=self._unregister_child,
        )
