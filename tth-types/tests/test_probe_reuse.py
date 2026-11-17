"""A session create reuses the probe made just before it; other probes run."""

from __future__ import annotations

import asyncio

import pytest

from tth_types.enums import HarnessKind
from tth_types.harness import HarnessConfiguration
from tth_types.probe_reuse import RECENT_PROBE_SECONDS, RecentProbes, reusing_recent_probe


class _Harness:
    """Counts launches; each probe reports which launch answered it."""

    def __init__(self) -> None:
        self.launches = 0
        self.fail_next = False

    async def probe(self, config: HarnessConfiguration) -> tuple[str, int]:
        self.launches += 1
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("harness did not start")
        return config.working_directory, self.launches


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _config(working_directory: str = "/work", **fields: object) -> HarnessConfiguration:
    return HarnessConfiguration.model_validate(
        {"kind": HarnessKind.CODEX, "working_directory": working_directory, **fields}
    )


def test_a_probe_outside_a_session_create_always_runs() -> None:
    harness = _Harness()
    probe = RecentProbes(harness.probe)

    async def scenario() -> None:
        assert await probe(_config()) == ("/work", 1)
        assert await probe(_config()) == ("/work", 2)

    asyncio.run(scenario())
    assert harness.launches == 2


def test_a_session_create_reuses_the_probe_made_just_before() -> None:
    harness = _Harness()
    probe = RecentProbes(harness.probe)

    async def scenario() -> None:
        first = await probe(_config())
        with reusing_recent_probe():
            assert await probe(_config()) is first
            # Under a timeout too: ``asyncio.wait_for`` ran its awaitable in a
            # task of its own before Python 3.12.
            assert await asyncio.wait_for(probe(_config()), timeout=5) is first
        # Leaving the create ends the reuse.
        assert await probe(_config()) == ("/work", 2)

    asyncio.run(scenario())
    assert harness.launches == 2


def test_a_session_create_with_nothing_recent_probes_and_remembers() -> None:
    harness = _Harness()
    probe = RecentProbes(harness.probe)

    async def scenario() -> None:
        with reusing_recent_probe():
            first = await probe(_config())
            assert await probe(_config()) is first

    asyncio.run(scenario())
    assert harness.launches == 1


def test_only_the_same_configuration_is_reused() -> None:
    harness = _Harness()
    probe = RecentProbes(harness.probe)

    async def scenario() -> None:
        await probe(_config())
        with reusing_recent_probe():
            assert await probe(_config("/other")) == ("/other", 2)
            assert await probe(_config(model="another-model")) == ("/work", 3)
            assert await probe(_config()) == ("/work", 1)

    asyncio.run(scenario())
    assert harness.launches == 3


def test_a_result_older_than_the_window_is_not_reused() -> None:
    harness = _Harness()
    clock = _Clock()
    probe = RecentProbes(harness.probe, clock=clock)

    async def scenario() -> None:
        await probe(_config())
        clock.now += RECENT_PROBE_SECONDS - 0.5
        with reusing_recent_probe():
            assert await probe(_config()) == ("/work", 1)
            clock.now += 1.0
            assert await probe(_config()) == ("/work", 2)

    asyncio.run(scenario())


def test_the_latest_probe_replaces_what_a_session_create_reuses() -> None:
    harness = _Harness()
    probe = RecentProbes(harness.probe)

    async def scenario() -> None:
        await probe(_config())
        await probe(_config())
        with reusing_recent_probe():
            assert await probe(_config()) == ("/work", 2)

    asyncio.run(scenario())


def test_a_failed_probe_is_not_remembered() -> None:
    harness = _Harness()
    probe = RecentProbes(harness.probe)

    async def scenario() -> None:
        harness.fail_next = True
        with pytest.raises(RuntimeError):
            await probe(_config())
        with reusing_recent_probe():
            assert await probe(_config()) == ("/work", 2)

    asyncio.run(scenario())


def test_expired_results_are_dropped_and_forget_drops_the_rest() -> None:
    harness = _Harness()
    clock = _Clock()
    probe = RecentProbes(harness.probe, clock=clock)

    async def scenario() -> None:
        await probe(_config("/a"))
        clock.now += RECENT_PROBE_SECONDS + 1
        await probe(_config("/b"))
        assert len(probe._results) == 1
        probe.forget()
        with reusing_recent_probe():
            assert await probe(_config("/b")) == ("/b", 3)

    asyncio.run(scenario())
