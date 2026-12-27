"""Discoveries shared between probes, and their end with the split.

Vendored identically into every split that has ``runtime/discovery.py`` (see
scripts/check_split_drift.py).
"""

from __future__ import annotations

import asyncio
import shutil
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from tth_types.enums import ErrorCode
from tth_types.errors import DomainError
from tth_types.harness import HarnessCapabilities

from tth_antigravity import service
from tth_antigravity.runtime import discovery
from tth_antigravity.runtime.spec import ProcessSpec
from tth_antigravity.runtime.supervisor import ProcessSupervisor
from tth_antigravity.shared.policy import RuntimePolicy


@pytest.fixture
def discoveries() -> discovery.SharedDiscovery[str, str]:
    return discovery.SharedDiscovery("test-discovery")


async def test_probes_share_a_discovery_that_outlives_a_cancelled_one(
    discoveries: discovery.SharedDiscovery[str, str],
) -> None:
    started, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def discover(_supervisor: ProcessSupervisor) -> str:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return "models"

    first = asyncio.create_task(discoveries.result("key", discover))
    await started.wait()
    second = asyncio.create_task(discoveries.result("key", discover))
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    assert await second == "models"
    assert await discoveries.result("key", discover) == "models"
    assert calls == 1
    assert await discoveries.result("another key", discover) == "models"
    assert calls == 2


async def test_a_failed_discovery_is_not_kept(
    discoveries: discovery.SharedDiscovery[str, str],
) -> None:
    async def fail(_supervisor: ProcessSupervisor) -> str:
        raise RuntimeError("no models")

    async def discover(_supervisor: ProcessSupervisor) -> str:
        return "models"

    with pytest.raises(RuntimeError, match="no models"):
        await discoveries.result("key", fail)
    assert await discoveries.result("key", discover) == "models"


@pytest.mark.parametrize("creation_timeout", [0.01, 10.0])
async def test_shutdown_ends_a_cli_that_is_still_being_created(
    discoveries: discovery.SharedDiscovery[str, str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    creation_timeout: float,
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    children: list[asyncio.subprocess.Process] = []
    supervisors: list[ProcessSupervisor] = []

    class GatedSupervisor(ProcessSupervisor):
        def __init__(self) -> None:
            super().__init__(
                RuntimePolicy(creation_timeout=creation_timeout, terminate_escalation=0.05)
            )
            supervisors.append(self)

        async def _create_process(
            self, spec: ProcessSpec
        ) -> tuple[asyncio.subprocess.Process, object | None]:
            entered.set()
            await release.wait()
            child, job = await super()._create_process(spec)
            children.append(child)
            return child, job

    monkeypatch.setattr(discovery, "ProcessSupervisor", GatedSupervisor)
    executable = tmp_path / "python"
    shutil.copy2(Path(sys.executable).resolve(), executable)

    async def discover(supervisor: ProcessSupervisor) -> str:
        launch = supervisor.build_launch_snapshot(
            executable_path=str(executable),
            working_directory=str(tmp_path),
            capabilities=HarnessCapabilities(kind=service.KIND, version="test"),
            model=None,
            mode=None,
            adapter_version="test",
        )
        await supervisor.spawn(
            ProcessSpec(
                conversation_id=uuid4(),
                binding_id=uuid4(),
                process_id=uuid4(),
                launch=launch,
                argv=("-c", "import time; time.sleep(30)"),
            )
        )
        raise AssertionError("the split shut down first")

    probe = asyncio.create_task(discoveries.result("key", discover))
    await asyncio.wait_for(entered.wait(), 1)
    if creation_timeout < 1:
        with pytest.raises(DomainError) as timeout:
            await asyncio.wait_for(probe, 1)
        assert timeout.value.code is ErrorCode.RUNTIME_TIMEOUT
        # The next probe tries again while the first creation is still owned.
        entered.clear()
        probe = asyncio.create_task(discoveries.result("key", discover))
        await asyncio.wait_for(entered.wait(), 1)

    shutdown = asyncio.create_task(discoveries.shutdown())
    await asyncio.sleep(0.02)
    assert not shutdown.done()
    with pytest.raises(DomainError, match="shutting down"):
        await discoveries.result("another key", discover)
    repeated = asyncio.create_task(discoveries.shutdown())
    await asyncio.sleep(0)
    repeated.cancel()
    await asyncio.sleep(0)
    assert not repeated.done()
    release.set()
    await asyncio.wait_for(shutdown, 2)
    with pytest.raises(asyncio.CancelledError):
        await repeated
    await discoveries.shutdown()
    await asyncio.gather(probe, return_exceptions=True)

    assert len(children) == (2 if creation_timeout < 1 else 1)
    assert all(child.returncode is not None for child in children)
    (supervisor,) = supervisors
    assert not supervisor._creation_tasks
    assert not supervisor._late_cleanup_tasks
