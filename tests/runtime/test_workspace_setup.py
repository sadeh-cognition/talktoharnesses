"""Workspace setup (repo-declared .tth/setup.sh) around every session-opening path."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from tests.runtime.conftest import FakeAdapter, ResumingSdkAdapter, make_state
from tests.runtime.memory_persistence import MemoryPersistence

from talktoharnesses.domain import DomainError, ErrorCode, HarnessKind
from talktoharnesses.domain.enums import ProcessStatus
from talktoharnesses.domain.models import HarnessConfiguration
from talktoharnesses.domain.transitions import ConversationState
from talktoharnesses.providers import AdapterRegistry
from talktoharnesses.providers.adapter import (
    HarnessSession,
    ResumeSessionRequest,
    StartSessionRequest,
)
from talktoharnesses.remote.sandbox_workspace import (
    SETUP_FILE,
    WorkspaceSetupFailed,
    WorkspaceSetupFailureReason,
    WorkspaceSetupOutcome,
    WorkspaceSetupStarted,
)
from talktoharnesses.runtime import RuntimeManager, RuntimePolicy


def _exit_status_failure(workdir: Path) -> WorkspaceSetupFailed:
    return WorkspaceSetupFailed(
        "exit_status",
        kind=HarnessKind.OPENCODE,
        working_directory=str(workdir),
        message=f"{SETUP_FILE} exited with status 7",
        exit_code=7,
        output_tail="boom\n",
    )


class _ProvisioningAdapter(FakeAdapter):
    """Remote-shaped adapter exposing the ``prepare_workspace`` hook.

    ``outcome`` and ``failure`` apply to every directory unless ``outcomes``
    or ``failures`` name the directory.
    """

    def __init__(
        self,
        *,
        outcome: Any = None,
        failure: WorkspaceSetupFailed | None = None,
        outcomes: dict[str, WorkspaceSetupOutcome] | None = None,
        failures: dict[str, WorkspaceSetupFailed] | None = None,
    ) -> None:
        super().__init__()
        self.outcome = outcome
        self.failure = failure
        self.outcomes = outcomes or {}
        self.failures = failures or {}
        self.prepare_calls: list[HarnessConfiguration] = []
        self.prepared_directories: list[str] = []
        self.start_calls = 0

    async def prepare_workspace(
        self, configuration: HarnessConfiguration, *, working_directory: str, on_started: Any = None
    ) -> Any:
        self.prepare_calls.append(configuration)
        self.prepared_directories.append(working_directory)
        failure = self.failures.get(working_directory, self.failure)
        outcome = self.outcomes.get(working_directory, self.outcome)
        ran = failure is not None or (outcome is not None and outcome.status == "succeeded")
        if on_started is not None and ran:
            on_started(
                WorkspaceSetupStarted(
                    working_directory=working_directory,
                    setup_file=".tth/setup.sh",
                    stamp="stamp-1",
                )
            )
            # Let the started event commit while "the script runs".
            await asyncio.sleep(0)
        if failure is not None:
            raise failure
        return outcome

    async def start(self, request: StartSessionRequest) -> HarnessSession:
        self.start_calls += 1
        return await super().start(request)


def _provisioning_manager(
    adapter: _ProvisioningAdapter,
    *,
    short_policy: RuntimePolicy,
    workdir: Path,
    now: datetime,
) -> tuple[RuntimeManager, MemoryPersistence, ConversationState]:
    store = MemoryPersistence()
    state = make_state(now=now, workdir=workdir)
    store.seed(state)
    reg = AdapterRegistry()
    reg.register(HarnessKind.OPENCODE, lambda: adapter)
    return RuntimeManager(store, reg, policy=short_policy), store, state


@pytest.mark.asyncio
async def test_workspace_setup_events_bracket_session_start(
    short_policy: RuntimePolicy, owned_python: Path, workdir: Path, now: datetime
) -> None:
    adapter = _ProvisioningAdapter(
        outcome=WorkspaceSetupOutcome(
            status="succeeded",
            working_directory=str(workdir),
            exit_code=0,
            duration_ms=42,
            output_tail="installed\n",
        )
    )
    mgr, store, state = _provisioning_manager(
        adapter, short_policy=short_policy, workdir=workdir, now=now
    )

    await mgr.start(
        conversation_id=state.conversation.id,
        owner_id="owner-1",
        configuration=state.binding.configuration,  # type: ignore[union-attr]
    )

    assert adapter.prepare_calls == [state.binding.configuration]  # type: ignore[union-attr]
    events = store.events[state.conversation.id]
    types = [event.type for event in events]
    assert types.index("workspace_setup_started") < types.index("workspace_setup_completed")
    assert types.index("workspace_setup_completed") < types.index("session_started")
    started = next(e.payload for e in events if e.type == "workspace_setup_started")
    completed = next(e.payload for e in events if e.type == "workspace_setup_completed")
    assert started.stamp == "stamp-1"  # type: ignore[union-attr]
    assert completed.status == "succeeded"  # type: ignore[union-attr]
    assert completed.duration_ms == 42  # type: ignore[union-attr]
    assert completed.output_tail == "installed\n"  # type: ignore[union-attr]
    assert [e.sequence for e in events] == list(range(1, len(events) + 1))
    await mgr.shutdown()


def _with_workspace_roots(
    state: ConversationState, store: MemoryPersistence, roots: tuple[str, ...]
) -> tuple[ConversationState, HarnessConfiguration]:
    """``state`` with its harness writing to ``roots`` as well, reseeded in ``store``."""
    assert state.binding is not None
    configuration = state.binding.configuration.model_copy(update={"workspace_roots": roots})
    state = state.model_copy(
        update={"binding": state.binding.model_copy(update={"configuration": configuration})}
    )
    store.seed(state)
    return state, configuration


def _directories(tmp_path: Path, *names: str) -> list[Path]:
    """Existing directories for workspace roots, which the manager resolves strictly."""
    directories = [tmp_path / name for name in names]
    for directory in directories:
        directory.mkdir()
    return directories


def _succeeded(directory: Path) -> WorkspaceSetupOutcome:
    return WorkspaceSetupOutcome(
        status="succeeded", working_directory=str(directory), exit_code=0, duration_ms=1
    )


@pytest.mark.asyncio
async def test_workspace_roots_are_set_up_after_the_working_directory(
    short_policy: RuntimePolicy, owned_python: Path, workdir: Path, now: datetime, tmp_path: Path
) -> None:
    companion, other = _directories(tmp_path, "companion", "other")
    adapter = _ProvisioningAdapter(
        outcomes={str(d): _succeeded(d) for d in (workdir, companion, other)}
    )
    mgr, store, state = _provisioning_manager(
        adapter, short_policy=short_policy, workdir=workdir, now=now
    )
    # The working directory and a repeated root are set up once each.
    state, configuration = _with_workspace_roots(
        state, store, (str(workdir), str(companion), str(other), str(companion))
    )

    await mgr.start(
        conversation_id=state.conversation.id, owner_id="owner-1", configuration=configuration
    )

    assert adapter.prepared_directories == [str(workdir), str(companion), str(other)]
    events = store.events[state.conversation.id]
    setup = [
        (event.type, event.payload.working_directory)  # type: ignore[union-attr]
        for event in events
        if event.type.startswith("workspace_setup_")
    ]
    assert setup == [
        (event_type, str(directory))
        for directory in (workdir, companion, other)
        for event_type in ("workspace_setup_started", "workspace_setup_completed")
    ]
    types = [event.type for event in events]
    assert max(i for i, t in enumerate(types) if t.startswith("workspace_setup_")) < types.index(
        "session_started"
    )
    assert [e.sequence for e in events] == list(range(1, len(events) + 1))
    await mgr.shutdown()


class _RespellingAdapter(_ProvisioningAdapter):
    """Reports every directory as a sandbox spelling, the way a sandbox that
    binds a linked root at its resolved path does."""

    @staticmethod
    def sandbox_spelling(directory: str) -> str:
        return f"/mnt/sandbox{directory}"

    async def prepare_workspace(
        self, configuration: HarnessConfiguration, *, working_directory: str, on_started: Any = None
    ) -> Any:
        spelled = self.sandbox_spelling(working_directory)

        def respelled(event: WorkspaceSetupStarted) -> None:
            on_started(
                WorkspaceSetupStarted(
                    working_directory=spelled, setup_file=event.setup_file, stamp=event.stamp
                )
            )

        try:
            outcome = await super().prepare_workspace(
                configuration,
                working_directory=working_directory,
                on_started=None if on_started is None else respelled,
            )
        except WorkspaceSetupFailed as exc:
            raise WorkspaceSetupFailed(
                exc.reason,
                kind=HarnessKind.OPENCODE,
                working_directory=spelled,
                message=str(exc),
                exit_code=exc.exit_code,
                output_tail=exc.output_tail,
            ) from exc
        if outcome is None:
            return None
        return WorkspaceSetupOutcome(
            status=outcome.status,
            working_directory=spelled,
            exit_code=outcome.exit_code,
            duration_ms=outcome.duration_ms,
        )


@pytest.mark.asyncio
async def test_setup_events_name_directories_as_configured(
    short_policy: RuntimePolicy, owned_python: Path, workdir: Path, now: datetime, tmp_path: Path
) -> None:
    """A client matches setup events against the roots it configured, not the
    paths the sandbox binds them at."""
    (companion,) = _directories(tmp_path, "companion")
    adapter = _RespellingAdapter(
        outcome=_succeeded(workdir), failures={str(companion): _exit_status_failure(companion)}
    )
    mgr, store, state = _provisioning_manager(
        adapter, short_policy=short_policy, workdir=workdir, now=now
    )
    state, configuration = _with_workspace_roots(state, store, (str(companion),))

    with pytest.raises(DomainError):
        await mgr.start(
            conversation_id=state.conversation.id, owner_id="owner-1", configuration=configuration
        )

    setup = [
        (event.type, event.payload.working_directory)  # type: ignore[union-attr]
        for event in store.events[state.conversation.id]
        if event.type.startswith("workspace_setup_")
    ]
    assert setup == [
        (event_type, str(directory))
        for directory in (workdir, companion)
        for event_type in ("workspace_setup_started", "workspace_setup_completed")
    ]
    await mgr.shutdown()


@pytest.mark.asyncio
async def test_a_failed_workspace_root_setup_fails_the_session(
    short_policy: RuntimePolicy, owned_python: Path, workdir: Path, now: datetime, tmp_path: Path
) -> None:
    companion, other = _directories(tmp_path, "companion", "other")
    adapter = _ProvisioningAdapter(
        outcome=_succeeded(workdir), failures={str(companion): _exit_status_failure(companion)}
    )
    mgr, store, state = _provisioning_manager(
        adapter, short_policy=short_policy, workdir=workdir, now=now
    )
    state, configuration = _with_workspace_roots(state, store, (str(companion), str(other)))

    with pytest.raises(DomainError) as exc_info:
        await mgr.start(
            conversation_id=state.conversation.id, owner_id="owner-1", configuration=configuration
        )

    assert exc_info.value.code is ErrorCode.WORKSPACE_SETUP_FAILED
    # The roots after the failed one are not set up, and the harness never starts.
    assert adapter.prepared_directories == [str(workdir), str(companion)]
    assert adapter.start_calls == 0
    events = store.events[state.conversation.id]
    completed = [
        (e.payload.working_directory, e.payload.status)  # type: ignore[union-attr]
        for e in events
        if e.type == "workspace_setup_completed"
    ]
    assert completed == [(str(workdir), "succeeded"), (str(companion), "failed")]
    types = [event.type for event in events]
    assert "session_failed" in types
    assert "session_started" not in types
    await mgr.shutdown()


@pytest.mark.asyncio
async def test_candidate_sets_up_workspace_roots_without_events(
    short_policy: RuntimePolicy, owned_python: Path, workdir: Path, now: datetime, tmp_path: Path
) -> None:
    [companion] = _directories(tmp_path, "companion")
    adapter = _ProvisioningAdapter(outcomes={str(d): _succeeded(d) for d in (workdir, companion)})
    mgr, store, state = _provisioning_manager(
        adapter, short_policy=short_policy, workdir=workdir, now=now
    )
    state, configuration = _with_workspace_roots(state, store, (str(companion),))

    await mgr.start_candidate(
        conversation_id=state.conversation.id,
        owner_id="owner-1",
        binding_id=uuid4(),
        configuration=configuration,
    )

    assert adapter.prepared_directories == [str(workdir), str(companion)]
    assert not store.events.get(state.conversation.id)
    await mgr.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [None, "skipped", "absent"], ids=["disabled", "skip", "absent"])
async def test_quiet_workspace_outcomes_emit_no_events(
    short_policy: RuntimePolicy,
    owned_python: Path,
    workdir: Path,
    now: datetime,
    outcome: str | None,
) -> None:
    adapter = _ProvisioningAdapter(
        outcome=None
        if outcome is None
        else WorkspaceSetupOutcome(status=outcome, working_directory=str(workdir))  # type: ignore[arg-type]
    )
    mgr, store, state = _provisioning_manager(
        adapter, short_policy=short_policy, workdir=workdir, now=now
    )

    await mgr.start(
        conversation_id=state.conversation.id,
        owner_id="owner-1",
        configuration=state.binding.configuration,  # type: ignore[union-attr]
    )

    types = [event.type for event in store.events[state.conversation.id]]
    assert "workspace_setup_started" not in types
    assert "workspace_setup_completed" not in types
    assert "session_started" in types
    await mgr.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "status"), [("exit_status", "failed"), ("timeout", "timed_out")]
)
async def test_workspace_setup_failure_fails_the_session_before_the_harness_starts(
    short_policy: RuntimePolicy,
    owned_python: Path,
    workdir: Path,
    now: datetime,
    reason: WorkspaceSetupFailureReason,
    status: str,
) -> None:
    adapter = _ProvisioningAdapter(
        failure=WorkspaceSetupFailed(
            reason,
            kind=HarnessKind.OPENCODE,
            working_directory=str(workdir),
            message=f"{SETUP_FILE} exited with status 7",
            exit_code=7 if reason == "exit_status" else None,
            output_tail="npm ERR! boom\n",
        )
    )
    mgr, store, state = _provisioning_manager(
        adapter, short_policy=short_policy, workdir=workdir, now=now
    )

    with pytest.raises(DomainError) as exc_info:
        await mgr.start(
            conversation_id=state.conversation.id,
            owner_id="owner-1",
            configuration=state.binding.configuration,  # type: ignore[union-attr]
        )

    assert exc_info.value.code is ErrorCode.WORKSPACE_SETUP_FAILED
    assert adapter.start_calls == 0
    assert adapter.closed is True
    events = store.events[state.conversation.id]
    types = [event.type for event in events]
    assert types.index("workspace_setup_started") < types.index("workspace_setup_completed")
    assert types.index("workspace_setup_completed") < types.index("session_failed")
    assert "session_started" not in types
    completed = next(e.payload for e in events if e.type == "workspace_setup_completed")
    assert completed.status == status  # type: ignore[union-attr]
    assert completed.output_tail == "npm ERR! boom\n"  # type: ignore[union-attr]
    failed = next(e.payload for e in events if e.type == "session_failed")
    assert failed.error_code == "workspace_setup_failed"  # type: ignore[union-attr]
    assert SETUP_FILE in failed.message  # type: ignore[union-attr]
    assert mgr.get_runtime(state.conversation.id) is None


class _HangingProvisioningAdapter(_ProvisioningAdapter):
    """Setup that never finishes; models the uncancellable docker exec thread."""

    def __init__(self) -> None:
        super().__init__()
        self.captured_on_started: Any = None
        self.entered = asyncio.Event()

    async def prepare_workspace(
        self, configuration: HarnessConfiguration, *, working_directory: str, on_started: Any = None
    ) -> Any:
        self.prepare_calls.append(configuration)
        self.captured_on_started = on_started
        self.entered.set()
        await asyncio.Event().wait()


@pytest.mark.asyncio
async def test_setup_progress_after_cancelled_startup_cannot_revive_the_process(
    short_policy: RuntimePolicy, owned_python: Path, workdir: Path, now: datetime
) -> None:
    adapter = _HangingProvisioningAdapter()
    mgr, store, state = _provisioning_manager(
        adapter, short_policy=short_policy, workdir=workdir, now=now
    )
    cid = state.conversation.id
    task = asyncio.create_task(
        mgr.start(
            conversation_id=cid,
            owner_id="owner-1",
            configuration=state.binding.configuration,  # type: ignore[union-attr]
        )
    )
    await asyncio.wait_for(adapter.entered.wait(), timeout=1)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    types = [event.type for event in store.events[cid]]
    assert "session_failed" in types

    # The worker thread reports "start" only now, after the session failed.
    adapter.captured_on_started(
        WorkspaceSetupStarted(
            working_directory=str(workdir), setup_file=".tth/setup.sh", stamp="late"
        )
    )
    for _ in range(5):
        await asyncio.sleep(0)

    assert [event.type for event in store.events[cid]] == types
    processes = [record for record in store.processes.values() if record.conversation_id == cid]
    assert [record.status for record in processes] == [ProcessStatus.FAILED]
    assert mgr.get_runtime(cid) is None
    await mgr.shutdown()


class _ConflictOnceOnCompleted(MemoryPersistence):
    """A concurrent client write lands between the setup outcome and its commit."""

    def __init__(self) -> None:
        super().__init__()
        self.conflicts = 0

    async def commit_runtime_lifecycle(self, *args: Any, **kwargs: Any) -> Any:
        events = args[5]
        if self.conflicts == 0 and any(e.type == "workspace_setup_completed" for e in events):
            self.conflicts += 1
            raise DomainError(ErrorCode.OPTIMISTIC_CONFLICT, "optimistic concurrency conflict")
        return await super().commit_runtime_lifecycle(*args, **kwargs)


@pytest.mark.asyncio
async def test_setup_failure_outlives_a_conflicting_completion_commit(
    short_policy: RuntimePolicy, owned_python: Path, workdir: Path, now: datetime
) -> None:
    adapter = _ProvisioningAdapter(failure=_exit_status_failure(workdir))
    store = _ConflictOnceOnCompleted()
    state = make_state(now=now, workdir=workdir)
    store.seed(state)
    reg = AdapterRegistry()
    reg.register(HarnessKind.OPENCODE, lambda: adapter)
    mgr = RuntimeManager(store, reg, policy=short_policy)

    with pytest.raises(DomainError) as exc_info:
        await mgr.start(
            conversation_id=state.conversation.id,
            owner_id="owner-1",
            configuration=state.binding.configuration,  # type: ignore[union-attr]
        )

    # The conflict was retried; the setup outcome is what the client sees.
    assert exc_info.value.code is ErrorCode.WORKSPACE_SETUP_FAILED
    assert store.conflicts == 1
    events = store.events[state.conversation.id]
    types = [event.type for event in events]
    assert types.index("workspace_setup_completed") < types.index("session_failed")
    failed = next(e.payload for e in events if e.type == "session_failed")
    assert failed.error_code == "workspace_setup_failed"  # type: ignore[union-attr]
    await mgr.shutdown()


@pytest.mark.asyncio
async def test_candidate_runs_workspace_setup_without_events(
    short_policy: RuntimePolicy, owned_python: Path, workdir: Path, now: datetime
) -> None:
    adapter = _ProvisioningAdapter(
        outcome=WorkspaceSetupOutcome(
            status="succeeded", working_directory=str(workdir), exit_code=0, duration_ms=1
        )
    )
    mgr, store, state = _provisioning_manager(
        adapter, short_policy=short_policy, workdir=workdir, now=now
    )
    binding_id = uuid4()

    candidate = await mgr.start_candidate(
        conversation_id=state.conversation.id,
        owner_id="owner-1",
        binding_id=binding_id,
        configuration=state.binding.configuration,  # type: ignore[union-attr]
    )

    assert adapter.prepare_calls == [state.binding.configuration]  # type: ignore[union-attr]
    assert not store.events.get(state.conversation.id)
    assert mgr.get_candidate(binding_id) is candidate
    await mgr.shutdown()


class _ProvisioningResumeAdapter(_ProvisioningAdapter, ResumingSdkAdapter):
    """Resumable adapter with the ``prepare_workspace`` hook."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.resume_calls = 0

    async def resume(self, request: ResumeSessionRequest) -> HarnessSession:
        self.resume_calls += 1
        return await super().resume(request)


def _recovery_fixture(
    adapter: _ProvisioningResumeAdapter,
    *,
    short_policy: RuntimePolicy,
    workdir: Path,
    now: datetime,
) -> tuple[RuntimeManager, MemoryPersistence, ConversationState]:
    store = MemoryPersistence()
    state = make_state(now=now, workdir=workdir)
    assert state.binding is not None
    binding = state.binding.model_copy(update={"native_session_id": "native-resume-1"})
    state = state.model_copy(update={"binding": binding})
    store.seed(state)
    store.ownership[state.conversation.id] = ("worker-a", 3, datetime.now(UTC) + timedelta(hours=1))
    registry = AdapterRegistry()
    registry.register(HarnessKind.OPENCODE, lambda: adapter)
    return RuntimeManager(store, registry, policy=short_policy), store, state


@pytest.mark.asyncio
async def test_recovery_resume_runs_workspace_setup_with_events(
    short_policy: RuntimePolicy, owned_python: Path, workdir: Path, now: datetime
) -> None:
    adapter = _ProvisioningResumeAdapter(
        outcome=WorkspaceSetupOutcome(
            status="succeeded", working_directory=str(workdir), exit_code=0, duration_ms=7
        )
    )
    mgr, store, state = _recovery_fixture(
        adapter, short_policy=short_policy, workdir=workdir, now=now
    )
    cid = state.conversation.id

    managed, _ = await mgr.resume_for_recovery(
        cid,
        "owner-1",
        state.binding.configuration,  # type: ignore[union-attr]
        "native-resume-1",
        worker_id="worker-a",
        fence=3,
        expected_binding_kind=HarnessKind.OPENCODE,
        previous_launch=None,
    )

    assert adapter.prepare_calls == [state.binding.configuration]  # type: ignore[union-attr]
    assert adapter.resume_calls == 1
    assert mgr.get_runtime(cid) is managed
    events = store.events[cid]
    types = [event.type for event in events]
    assert types.index("workspace_setup_started") < types.index("workspace_setup_completed")
    assert types.index("workspace_setup_completed") < types.index("session_resumed")
    assert [e.sequence for e in events] == list(range(1, len(events) + 1))
    await mgr.close(cid, reason="test")


@pytest.mark.asyncio
async def test_recovery_resume_fails_when_workspace_setup_fails(
    short_policy: RuntimePolicy, owned_python: Path, workdir: Path, now: datetime
) -> None:
    adapter = _ProvisioningResumeAdapter(failure=_exit_status_failure(workdir))
    mgr, store, state = _recovery_fixture(
        adapter, short_policy=short_policy, workdir=workdir, now=now
    )
    cid = state.conversation.id

    with pytest.raises(DomainError) as exc_info:
        await mgr.resume_for_recovery(
            cid,
            "owner-1",
            state.binding.configuration,  # type: ignore[union-attr]
            "native-resume-1",
            worker_id="worker-a",
            fence=3,
            expected_binding_kind=HarnessKind.OPENCODE,
            previous_launch=None,
        )

    assert exc_info.value.code is ErrorCode.WORKSPACE_SETUP_FAILED
    assert adapter.resume_calls == 0
    assert adapter.closed is True
    assert mgr.get_runtime(cid) is None
    types = [event.type for event in store.events[cid]]
    assert "workspace_setup_completed" in types
    assert "session_resumed" not in types
    await mgr.shutdown()


@pytest.mark.asyncio
async def test_recovery_resume_sets_up_workspace_roots_and_fails_on_one(
    short_policy: RuntimePolicy, owned_python: Path, workdir: Path, now: datetime, tmp_path: Path
) -> None:
    companion, other = _directories(tmp_path, "companion", "other")
    adapter = _ProvisioningResumeAdapter(
        outcome=_succeeded(workdir), failures={str(companion): _exit_status_failure(companion)}
    )
    mgr, store, state = _recovery_fixture(
        adapter, short_policy=short_policy, workdir=workdir, now=now
    )
    state, configuration = _with_workspace_roots(state, store, (str(companion), str(other)))
    cid = state.conversation.id

    with pytest.raises(DomainError) as exc_info:
        await mgr.resume_for_recovery(
            cid,
            "owner-1",
            configuration,
            "native-resume-1",
            worker_id="worker-a",
            fence=3,
            expected_binding_kind=HarnessKind.OPENCODE,
            previous_launch=None,
        )

    assert exc_info.value.code is ErrorCode.WORKSPACE_SETUP_FAILED
    # The failed root rejects the native resume; the roots after it are not set up.
    assert adapter.prepared_directories == [str(workdir), str(companion)]
    assert adapter.resume_calls == 0
    events = store.events[cid]
    completed = [
        (e.payload.working_directory, e.payload.status)  # type: ignore[union-attr]
        for e in events
        if e.type == "workspace_setup_completed"
    ]
    assert completed == [(str(workdir), "succeeded"), (str(companion), "failed")]
    assert "session_resumed" not in [event.type for event in events]
    await mgr.shutdown()
