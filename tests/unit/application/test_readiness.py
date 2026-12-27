"""ReadinessProbeMonitor unit tests with an injected clock and fake adapters."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from tests.runtime.memory_persistence import MemoryPersistence

from talktoharnesses.application import readiness
from talktoharnesses.application.readiness import PROBE_FRESHNESS, ReadinessProbeMonitor
from talktoharnesses.domain.enums import ErrorCode, HarnessKind
from talktoharnesses.domain.errors import DomainError
from talktoharnesses.domain.models import HarnessCapabilities, HarnessConfiguration, HarnessInstance
from talktoharnesses.providers.registry import AdapterRegistry


class _Clock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now = self.now + delta


class _OkAdapter:
    kind = HarnessKind.GROK

    async def probe(self, config: HarnessConfiguration) -> HarnessCapabilities:
        return HarnessCapabilities(
            kind=HarnessKind.GROK,
            version="1.0.0",
            supports_steer=True,
            models=(),
            modes=(),
        )


class _FailAdapter:
    kind = HarnessKind.GROK

    async def probe(self, config: HarnessConfiguration) -> HarnessCapabilities:
        raise DomainError(ErrorCode.PROVIDER_INCOMPATIBLE, "probe failed")


def _harness(*, harness_id: UUID | None = None) -> HarnessInstance:
    return HarnessInstance(
        id=harness_id or uuid4(),
        owner_id="owner",
        name="h",
        kind=HarnessKind.GROK,
        configuration=HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp/ws"),
        created_at=datetime(2026, 8, 9, 12, 0, 0, tzinfo=UTC),
    )


def _caps() -> HarnessCapabilities:
    return HarnessCapabilities(
        kind=HarnessKind.GROK,
        version="1.0.0",
        supports_steer=False,
        models=(),
        modes=(),
    )


@pytest.mark.asyncio
async def test_start_probes_until_one_succeeds_in_harness_id_order() -> None:
    clock = _Clock(datetime(2026, 8, 9, 12, 0, 0, tzinfo=UTC))
    persistence = MemoryPersistence()
    early = _harness(harness_id=UUID("00000000-0000-0000-0000-000000000001"))
    late = _harness(harness_id=UUID("00000000-0000-0000-0000-000000000002"))
    await persistence.create_harness(late)
    await persistence.create_harness(early)

    probed: list[UUID] = []
    original_save = persistence.save_harness_probe

    async def _save(
        harness_id: UUID,
        owner_id: str,
        capabilities: HarnessCapabilities,
        *,
        probed_at: datetime,
    ):
        probed.append(harness_id)
        return await original_save(harness_id, owner_id, capabilities, probed_at=probed_at)

    persistence.save_harness_probe = _save  # type: ignore[method-assign]

    registry = AdapterRegistry()
    registry.register(HarnessKind.GROK, lambda: _OkAdapter())  # type: ignore[arg-type, return-value]
    monitor = ReadinessProbeMonitor(persistence, registry, clock)
    await monitor.start()
    try:
        assert probed == [early.id]
        assert monitor.is_fresh(clock())
        assert await monitor.has_fresh_probe(clock())
    finally:
        await monitor.shutdown()


@pytest.mark.asyncio
async def test_unavailable_adapter_skips_probing() -> None:
    clock = _Clock(datetime(2026, 8, 9, 12, 0, 0, tzinfo=UTC))
    persistence = MemoryPersistence()
    await persistence.create_harness(_harness())
    registry = AdapterRegistry()
    registry.register(HarnessKind.GROK, lambda: _OkAdapter())  # type: ignore[arg-type, return-value]
    gated: list[HarnessConfiguration] = []

    async def available_adapter(configuration: HarnessConfiguration) -> None:
        gated.append(configuration)

    monitor = ReadinessProbeMonitor(persistence, registry, clock, adapter_factory=available_adapter)
    await monitor.start()
    try:
        assert gated == [_harness().configuration]
        assert monitor.is_fresh(clock()) is False
    finally:
        await monitor.shutdown()


@pytest.mark.asyncio
async def test_available_adapter_probes_without_using_foreground_registry() -> None:
    clock = _Clock(datetime(2026, 8, 9, 12, 0, 0, tzinfo=UTC))
    persistence = MemoryPersistence()
    await persistence.create_harness(_harness())
    registry = AdapterRegistry()

    async def available_adapter(configuration: HarnessConfiguration) -> _OkAdapter:
        return _OkAdapter()

    monitor = ReadinessProbeMonitor(persistence, registry, clock, adapter_factory=available_adapter)  # type: ignore[arg-type]
    await monitor.start()
    try:
        assert monitor.is_fresh(clock())
    finally:
        await monitor.shutdown()


@pytest.mark.asyncio
async def test_empty_registry_leaves_readiness_false() -> None:
    clock = _Clock(datetime(2026, 8, 9, 12, 0, 0, tzinfo=UTC))
    persistence = MemoryPersistence()
    registry = AdapterRegistry()
    registry.register(HarnessKind.GROK, lambda: _OkAdapter())  # type: ignore[arg-type, return-value]
    monitor = ReadinessProbeMonitor(persistence, registry, clock)
    await monitor.start()
    try:
        assert monitor.is_fresh(clock()) is False
        assert await monitor.has_fresh_probe(clock()) is False
    finally:
        await monitor.shutdown()


@pytest.mark.asyncio
async def test_failed_probes_leave_readiness_false() -> None:
    clock = _Clock(datetime(2026, 8, 9, 12, 0, 0, tzinfo=UTC))
    persistence = MemoryPersistence()
    await persistence.create_harness(_harness())
    registry = AdapterRegistry()
    registry.register(HarnessKind.GROK, lambda: _FailAdapter())  # type: ignore[arg-type, return-value]
    monitor = ReadinessProbeMonitor(persistence, registry, clock)
    await monitor.start()
    try:
        assert await monitor.has_fresh_probe(clock()) is False
    finally:
        await monitor.shutdown()


@pytest.mark.asyncio
async def test_notify_success_and_db_fallback_respect_freshness_window() -> None:
    clock = _Clock(datetime(2026, 8, 9, 12, 0, 0, tzinfo=UTC))
    persistence = MemoryPersistence()
    harness = _harness()
    await persistence.create_harness(harness)
    await persistence.save_harness_probe(
        harness.id,
        harness.owner_id,
        _caps(),
        probed_at=clock(),
    )
    registry = AdapterRegistry()
    monitor = ReadinessProbeMonitor(persistence, registry, clock)

    assert monitor.is_fresh(clock()) is False
    assert await monitor.has_fresh_probe(clock()) is True

    monitor.notify_success(clock(), harness.id)
    assert monitor.is_fresh(clock()) is True

    clock.advance(PROBE_FRESHNESS)
    assert monitor.is_fresh(clock()) is False
    assert await monitor.has_fresh_probe(clock()) is False


@pytest.mark.asyncio
async def test_an_unexpected_probe_failure_is_logged_with_its_cause(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = _Clock(datetime(2026, 8, 9, 12, 0, 0, tzinfo=UTC))
    persistence = MemoryPersistence()
    harness = _harness()
    await persistence.create_harness(harness)
    cause = ValueError("the split's reply has another schema")

    class _UnreadableReply(_OkAdapter):
        async def probe(self, config: HarnessConfiguration) -> HarnessCapabilities:
            raise cause

    registry = AdapterRegistry()
    registry.register(HarnessKind.GROK, lambda: _UnreadableReply())  # type: ignore[arg-type, return-value]
    monitor = ReadinessProbeMonitor(persistence, registry, clock)
    await monitor.start()
    await monitor.shutdown()
    logged = [r.exc_info for r in caplog.records if str(harness.id) in r.getMessage()]
    assert [info and info[1] for info in logged] == [cause]


@pytest.mark.asyncio
async def test_refresh_retries_remaining_after_preferred_fails() -> None:
    clock = _Clock(datetime(2026, 8, 9, 12, 0, 0, tzinfo=UTC))
    persistence = MemoryPersistence()
    first = _harness(harness_id=UUID("00000000-0000-0000-0000-000000000001"))
    second = _harness(harness_id=UUID("00000000-0000-0000-0000-000000000002"))
    await persistence.create_harness(first)
    await persistence.create_harness(second)

    registry = AdapterRegistry()
    registry.register(HarnessKind.GROK, lambda: _OkAdapter())  # type: ignore[arg-type, return-value]
    monitor = ReadinessProbeMonitor(persistence, registry, clock)

    probed: list[UUID] = []
    fail_first_on_refresh = False

    async def _probe_one(harness: HarnessInstance) -> bool:
        probed.append(harness.id)
        if fail_first_on_refresh and harness.id == first.id:
            return False
        monitor.notify_success(clock(), harness.id)
        return True

    monitor._probe_one = _probe_one  # type: ignore[method-assign]
    await monitor.start()
    assert monitor._successful_harness_id == first.id  # type: ignore[attr-defined]

    probed.clear()
    fail_first_on_refresh = True
    await monitor._refresh_cycle()  # type: ignore[attr-defined]
    assert probed[0] == first.id
    assert second.id in probed
    assert monitor._successful_harness_id == second.id  # type: ignore[attr-defined]
    await monitor.shutdown()


@pytest.mark.asyncio
async def test_probe_adapters_are_released_after_success_and_failure() -> None:
    """Each probe-only adapter must be aclose()d, or every cycle leaks a client."""
    clock = _Clock(datetime(2026, 8, 9, 12, 0, 0, tzinfo=UTC))
    persistence = MemoryPersistence()
    await persistence.create_harness(_harness())
    released: list[str] = []

    class _ClosableFail(_FailAdapter):
        async def aclose(self) -> None:
            released.append("fail")

    registry = AdapterRegistry()
    registry.register(HarnessKind.GROK, lambda: _ClosableFail())  # type: ignore[arg-type, return-value]
    monitor = ReadinessProbeMonitor(persistence, registry, clock)
    await monitor.start()
    try:
        assert released == ["fail"]
    finally:
        await monitor.shutdown()

    class _ClosableOk(_OkAdapter):
        async def aclose(self) -> None:
            released.append("ok")

    registry = AdapterRegistry()
    registry.register(HarnessKind.GROK, lambda: _ClosableOk())  # type: ignore[arg-type, return-value]
    monitor = ReadinessProbeMonitor(persistence, registry, clock)
    await monitor.start()
    try:
        assert released == ["fail", "ok"]
    finally:
        await monitor.shutdown()


class _CountingFailAdapter(_FailAdapter):
    probes = 0

    async def probe(self, config: HarnessConfiguration) -> HarnessCapabilities:
        type(self).probes += 1
        return await super().probe(config)


def _record_sleeps_until(
    stop_when: Callable[[], bool],
) -> tuple[list[float], asyncio.Event, Callable[[float], Awaitable[None]]]:
    """Record sleep delays and park once ``stop_when`` holds until monitor shutdown cancels it."""
    sleeps: list[float] = []
    reached = asyncio.Event()
    park = asyncio.Event()

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)
        if stop_when():
            reached.set()
            await park.wait()
        await asyncio.sleep(0)

    return sleeps, reached, fake_sleep


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lapsed_for",
    [timedelta(minutes=1), -timedelta(seconds=10)],
    ids=["stale", "inside the refresh lead"],
)
async def test_failing_refreshes_wait_between_passes(
    monkeypatch: pytest.MonkeyPatch, lapsed_for: timedelta
) -> None:
    """Before 2026-11-17 a refresh whose probes all failed left the deadline
    due, so the loop probed again at once, without ever sleeping."""
    monkeypatch.setattr(_CountingFailAdapter, "probes", 0)
    clock = _Clock(datetime(2026, 8, 9, 12, 0, 0, tzinfo=UTC))
    persistence = MemoryPersistence()
    harness = _harness()
    await persistence.create_harness(harness)
    registry = AdapterRegistry()
    registry.register(HarnessKind.GROK, lambda: _CountingFailAdapter())  # type: ignore[arg-type, return-value]
    sleeps, enough, fake_sleep = _record_sleeps_until(lambda: len(sleeps) >= 3)

    monitor = ReadinessProbeMonitor(persistence, registry, clock, sleep=fake_sleep)
    # An earlier success whose freshness has lapsed, or is about to.
    monitor.notify_success(clock() - PROBE_FRESHNESS - lapsed_for, harness.id)

    await monitor.start()
    try:
        await asyncio.wait_for(enough.wait(), timeout=2.0)
    finally:
        await monitor.shutdown()

    # The start pass, then one pass after each retry wait; without the wait,
    # the loop spun without ever calling sleep.
    assert sleeps == [readiness._RETRY_WHEN_STALE.total_seconds()] * 3
    assert _CountingFailAdapter.probes == 3


@pytest.mark.asyncio
async def test_a_refresh_that_succeeds_waits_for_the_next_deadline() -> None:
    clock = _Clock(datetime(2026, 8, 9, 12, 0, 0, tzinfo=UTC))
    persistence = MemoryPersistence()
    harness = _harness()
    await persistence.create_harness(harness)
    probes = 0
    sleeps, waiting_for_next, fake_sleep = _record_sleeps_until(lambda: probes >= 3)

    class _Recovering(_OkAdapter):
        async def probe(self, config: HarnessConfiguration) -> HarnessCapabilities:
            nonlocal probes
            probes += 1
            if probes < 3:
                raise DomainError(ErrorCode.PROVIDER_INCOMPATIBLE, "probe failed")
            return await super().probe(config)

    registry = AdapterRegistry()
    registry.register(HarnessKind.GROK, lambda: _Recovering())  # type: ignore[arg-type, return-value]
    monitor = ReadinessProbeMonitor(persistence, registry, clock, sleep=fake_sleep)

    await monitor.start()
    try:
        await asyncio.wait_for(waiting_for_next.wait(), timeout=2.0)
        assert monitor.is_fresh(clock())
    finally:
        await monitor.shutdown()

    # Two failed passes, each followed by the retry wait, then the success;
    # the next pass waits until the freshness deadline is near.
    retry = readiness._RETRY_WHEN_STALE.total_seconds()
    lead_wait = (PROBE_FRESHNESS - readiness._REFRESH_LEAD).total_seconds()
    assert probes == 3
    assert sleeps == [retry, retry, lead_wait]
