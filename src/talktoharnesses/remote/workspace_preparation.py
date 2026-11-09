"""Workspace setup orchestration, serialization, and callback lifetime."""

from __future__ import annotations

import asyncio
import errno
import logging
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

from tth_types.enums import HarnessKind

from talktoharnesses.remote import sandbox_workspace
from talktoharnesses.remote.sandbox_mounts import MountedPath
from talktoharnesses.remote.sandbox_workspace import WorkspaceSetupOutcome, WorkspaceSetupStarted

logger = logging.getLogger(__name__)
# Headroom over the runner's own deadline before the proxy gives up on the exec.
_WORKSPACE_SETUP_GRACE = 60.0


class SetupRunner(Protocol):
    def __call__(
        self,
        kind: HarnessKind,
        working_directory: str,
        *,
        timeout: float,
        redaction_patterns: tuple[str, ...],
        on_started: Callable[[WorkspaceSetupStarted], None],
    ) -> WorkspaceSetupOutcome: ...


@dataclass
class WorkspacePreparation:
    resolve: Callable[[HarnessKind, str], MountedPath]
    writable: Callable[[str], bool]
    run: SetupRunner
    timeout: float
    _locks: dict[tuple[HarnessKind, str], asyncio.Lock] = field(default_factory=dict)

    def _lock_for(self, kind: HarnessKind, directory: str) -> asyncio.Lock:
        return self._locks.setdefault((kind, directory), asyncio.Lock())

    def _target(self, kind: HarnessKind, directory: str, mounted: MountedPath) -> str | None:
        if mounted.host is None:
            return None
        try:
            mode = (mounted.host / sandbox_workspace.SETUP_FILE).stat().st_mode
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return None
            raise sandbox_workspace.WorkspaceSetupFailed(
                "runner_error",
                kind=kind,
                working_directory=directory,
                message=f"could not inspect workspace setup for {directory}: {exc}",
            ) from exc
        return mounted.sandbox if stat.S_ISREG(mode) else None

    async def prepare(
        self,
        kind: HarnessKind,
        working_directory: str,
        *,
        redaction_patterns: tuple[str, ...] = (),
        on_started: Callable[[WorkspaceSetupStarted], None] | None = None,
    ) -> WorkspaceSetupOutcome | None:
        mounted = await asyncio.to_thread(self.resolve, kind, working_directory)
        if not self.writable(mounted.sandbox):
            # Setup writes into the tree it provisions (.venv, node_modules),
            # which a read-only bind refuses: a dependency the policy shares
            # read-only is provisioned by whoever owns it.
            logger.info(
                "workspace setup skipped for %s: the %s sandbox binds it read-only",
                mounted.sandbox,
                kind.value,
            )
            return None
        target = await asyncio.to_thread(self._target, kind, working_directory, mounted)
        if target is None:
            return sandbox_workspace.WorkspaceSetupOutcome(
                status="absent", working_directory=working_directory
            )
        working_directory = target
        timeout = self.timeout
        loop = asyncio.get_running_loop()
        # Contract with the caller: ``on_started`` never fires after this
        # coroutine has returned. The worker thread outlives a cancelled or
        # timed-out await (a thread cannot be cancelled), so its callback is
        # dropped here rather than left for every caller to guard against.
        active = True

        def deliver(event: WorkspaceSetupStarted) -> None:
            if active and on_started is not None:
                on_started(event)

        def started(event: WorkspaceSetupStarted) -> None:
            if active:
                loop.call_soon_threadsafe(deliver, event)

        try:
            async with self._lock_for(kind, working_directory):
                try:
                    return await asyncio.wait_for(
                        asyncio.to_thread(
                            self.run,
                            kind,
                            working_directory,
                            timeout=timeout,
                            redaction_patterns=redaction_patterns,
                            on_started=started,
                        ),
                        timeout + _WORKSPACE_SETUP_GRACE,
                    )
                except TimeoutError:
                    raise sandbox_workspace.WorkspaceSetupFailed(
                        "timeout",
                        kind=kind,
                        working_directory=working_directory,
                        message=f"workspace setup for {working_directory} did not finish in time",
                    ) from None
        finally:
            active = False
