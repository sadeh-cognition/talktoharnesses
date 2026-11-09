"""Writable policy is enforced before setup-file inspection."""

from __future__ import annotations

import errno
import os
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path, PosixPath

import pytest
from tests.runtime.conftest import FakeAdapter, make_state
from tests.runtime.memory_persistence import MemoryPersistence

from talktoharnesses.domain import HarnessConfiguration, HarnessKind
from talktoharnesses.domain.events import (
    WorkspaceSetupCompletedPayload,
    WorkspaceSetupStartedPayload,
)
from talktoharnesses.domain.transitions import ConversationState
from talktoharnesses.remote.sandbox_mounts import MountedPath, resolve_mount
from talktoharnesses.remote.sandbox_workspace import (
    SETUP_FILE,
    WorkspaceSetupFailed,
    WorkspaceSetupOutcome,
    WorkspaceSetupStarted,
)
from talktoharnesses.remote.workspace_preparation import WorkspacePreparation
from talktoharnesses.runtime.workspace_setup import WorkspaceSetupRecorder, prepare_workspace


@pytest.mark.parametrize("readonly", [True, False], ids=["read-only", "writable"])
@pytest.mark.parametrize("error_number", [errno.EACCES, errno.EIO])
async def test_setup_inspection_respects_policy_and_preserves_writable_failures(
    tmp_path: Path, readonly: bool, error_number: int
) -> None:
    project = tmp_path / "project"
    dependency = project / "dependency"
    later = project / "later"
    for directory in (dependency, later):
        (directory / ".tth").mkdir(parents=True)
        (directory / SETUP_FILE).write_text("#!/bin/sh\n")
    alias = tmp_path / "mounted"
    alias.symlink_to(project, target_is_directory=True)
    failure = OSError(error_number, "setup inspection failed")
    inspected: list[Path] = []
    resolved: list[str] = []
    policies: list[str] = []
    executed: list[str] = []

    class InspectedPath(PosixPath):
        def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
            inspected.append(self)
            if self == dependency / SETUP_FILE:
                raise failure
            return super().stat(follow_symlinks=follow_symlinks)

    def resolve(kind: HarnessKind, directory: str) -> MountedPath:
        resolved.append(directory)
        mounted = resolve_mount(kind, directory, (str(alias),))
        assert mounted.host is not None
        return replace(mounted, host=InspectedPath(mounted.host))

    def writable(directory: str) -> bool:
        policies.append(directory)
        return not readonly or directory != str(alias / "dependency")

    def run(
        kind: HarnessKind,
        working_directory: str,
        *,
        timeout: float,
        redaction_patterns: tuple[str, ...],
        on_started: Callable[[WorkspaceSetupStarted], None],
    ) -> WorkspaceSetupOutcome:
        executed.append(working_directory)
        on_started(
            WorkspaceSetupStarted(
                working_directory=working_directory, setup_file=SETUP_FILE, stamp="s"
            )
        )
        return WorkspaceSetupOutcome(status="succeeded", working_directory=working_directory)

    preparation = WorkspacePreparation(resolve=resolve, writable=writable, run=run, timeout=1)

    class PreparingAdapter(FakeAdapter):
        async def prepare_workspace(
            self,
            configuration: HarnessConfiguration,
            *,
            working_directory: str,
            on_started: Callable[[WorkspaceSetupStarted], None] | None = None,
        ) -> WorkspaceSetupOutcome | None:
            return await preparation.prepare(
                configuration.kind, working_directory, on_started=on_started
            )

    now = datetime(2026, 11, 8, tzinfo=UTC)
    state = make_state(now=now, workdir=dependency)
    assert state.binding is not None
    configuration = state.binding.configuration.model_copy(
        update={"workspace_roots": (str(later),)}
    )
    persistence = MemoryPersistence()
    persistence.seed(state)
    cid = state.conversation.id
    binding_id = state.binding.id

    async def refresh() -> ConversationState:
        return await persistence.get_worker_snapshot(cid)

    def recorder(directory: str) -> WorkspaceSetupRecorder:
        return WorkspaceSetupRecorder(
            directory,
            persistence,
            lambda: now,
            conversation_id=cid,
            binding_id=binding_id,
            worker_id=None,
            fence=None,
            refresh=refresh,
        )

    if readonly:
        await prepare_workspace(PreparingAdapter(), configuration, recorder_factory=recorder)
        assert resolved == [str(dependency), str(later)]
        assert policies == [str(alias / "dependency"), str(alias / "later")]
        assert inspected == [later / SETUP_FILE]
        assert executed == [str(alias / "later")]
        events = persistence.events[cid]
        assert [event.type for event in events] == [
            "workspace_setup_started",
            "workspace_setup_completed",
        ]
        for event in events:
            assert isinstance(
                event.payload, (WorkspaceSetupStartedPayload, WorkspaceSetupCompletedPayload)
            )
            assert event.payload.working_directory == str(later)
    else:
        with pytest.raises(WorkspaceSetupFailed) as excinfo:
            await prepare_workspace(PreparingAdapter(), configuration, recorder_factory=recorder)
        assert excinfo.value.reason == "runner_error"
        assert excinfo.value.__cause__ is failure
        assert resolved == [str(dependency)]
        assert policies == [str(alias / "dependency")]
        assert inspected == [dependency / SETUP_FILE]
        assert not executed
        assert [event.type for event in persistence.events[cid]] == ["workspace_setup_completed"]
        payload = persistence.events[cid][0].payload
        assert isinstance(payload, WorkspaceSetupCompletedPayload)
        assert payload.status == "failed"
