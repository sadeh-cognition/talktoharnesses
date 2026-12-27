"""Service shutdown composes the real launch and discovery supervisors."""

from __future__ import annotations

import asyncio
import shutil
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from tth_types.enums import HarnessKind
from tth_types.harness import HarnessCapabilities, LaunchSnapshot

from tth_antigravity import service
from tth_antigravity.harness import probe
from tth_antigravity.runtime.discovery import _Running
from tth_antigravity.runtime.spec import ProcessSpec
from tth_antigravity.runtime.supervisor import ProcessSupervisor
from tth_antigravity.sessions import SessionStore
from tth_antigravity.shared.policy import RuntimePolicy


@pytest.mark.parametrize("cancel_spawn", [False, True])
async def test_shutdown_drains_primary_and_discovery_without_delaying_sessions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cancel_spawn: bool
) -> None:
    session_started = asyncio.Event()
    release = asyncio.Event()
    children: list[asyncio.subprocess.Process] = []

    class GatedSupervisor(ProcessSupervisor):
        def __init__(self) -> None:
            super().__init__(RuntimePolicy(terminate_escalation=0.02))
            self.entered = asyncio.Event()

        async def _create_process(
            self, spec: ProcessSpec
        ) -> tuple[asyncio.subprocess.Process, object | None]:
            self.entered.set()
            await release.wait()
            child, job = await super()._create_process(spec)
            children.append(child)
            return child, job

    class ObservedStore(SessionStore):
        async def shutdown(self) -> None:
            session_started.set()
            await super().shutdown()

    primary, discovery = GatedSupervisor(), GatedSupervisor()
    store = ObservedStore()
    monkeypatch.setattr(service, "_supervisor", primary)
    monkeypatch.setattr(service, "_shutdown_task", None)
    monkeypatch.setattr(service, "get_session_store", lambda: store)
    loop = asyncio.get_running_loop()
    probe.discoveries._running[loop] = _Running(discovery)
    executable = tmp_path / "python"
    shutil.copy2(Path(sys.executable).resolve(), executable)
    spec = ProcessSpec(
        conversation_id=uuid4(),
        binding_id=uuid4(),
        process_id=uuid4(),
        launch=LaunchSnapshot(
            resolved_executable=str(executable),
            working_directory=str(tmp_path),
            adapter_version="test",
            harness_version="test",
            capabilities=HarnessCapabilities(kind=HarnessKind.ANTIGRAVITY, version="test"),
        ),
        argv=("-c", "import time; time.sleep(30)"),
    )
    spawns = [asyncio.create_task(owner.spawn(spec)) for owner in (primary, discovery)]
    await asyncio.wait_for(asyncio.gather(primary.entered.wait(), discovery.entered.wait()), 1)
    if cancel_spawn:
        for spawn in spawns:
            spawn.cancel()
        await asyncio.gather(*spawns, return_exceptions=True)
    first = asyncio.create_task(service.shutdown())
    await asyncio.wait_for(session_started.wait(), 1)
    assert not first.done()
    async with asyncio.timeout(1):
        while not discovery._closing:
            await asyncio.sleep(0)
    for owner in (primary, discovery):
        assert owner._closing
        with pytest.raises(RuntimeError, match="shut down"):
            await owner.spawn(spec)
    second = asyncio.create_task(service.shutdown())
    await asyncio.sleep(0)
    second.cancel()
    await asyncio.sleep(0)
    assert not second.done()
    release.set()
    await asyncio.wait_for(first, 2)
    with pytest.raises(asyncio.CancelledError):
        await second
    await service.shutdown()
    results = await asyncio.gather(*spawns, return_exceptions=True)
    assert all(isinstance(result, BaseException) for result in results)
    assert len(children) == 2
    assert all(child.returncode is not None for child in children)
    for owner in (primary, discovery):
        assert not owner._creation_tasks
        assert not owner._late_cleanup_tasks
    assert loop not in probe.discoveries._running


async def test_shutdown_waits_for_other_drains_before_reporting_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started, release = asyncio.Event(), asyncio.Event()

    class FailedStore(SessionStore):
        async def shutdown(self) -> None:
            raise RuntimeError("session drain failed")

    class HeldSupervisor(ProcessSupervisor):
        async def _drain_creation(self) -> None:
            started.set()
            await release.wait()
            await super()._drain_creation()

    supervisor = HeldSupervisor()
    monkeypatch.setattr(service, "_supervisor", supervisor)
    monkeypatch.setattr(service, "_shutdown_task", None)
    monkeypatch.setattr(service, "get_session_store", FailedStore)
    first = asyncio.create_task(service.shutdown())
    await asyncio.wait_for(started.wait(), 1)
    await asyncio.sleep(0)
    assert not first.done()
    release.set()
    for caller in (first, service.shutdown()):
        with pytest.raises(ExceptionGroup, match="service shutdown failed") as failure:
            await caller
        assert str(failure.value.exceptions[0]) == "session drain failed"
    assert supervisor._shutdown_task is not None and supervisor._shutdown_task.done()
