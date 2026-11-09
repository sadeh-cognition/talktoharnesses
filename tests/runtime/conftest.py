"""Shared fixtures for runtime tests."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from tests.runtime.fakes import FakeAdapter, make_state
from tests.runtime.memory_persistence import MemoryPersistence

from talktoharnesses.domain import HarnessKind
from talktoharnesses.providers import AdapterRegistry
from talktoharnesses.runtime import RuntimePolicy


@pytest.fixture
def now() -> datetime:
    return datetime(2026, 8, 8, 12, 0, 0, tzinfo=UTC)


@pytest.fixture
def short_policy() -> RuntimePolicy:
    return RuntimePolicy(
        creation_timeout=2.0,
        start_resume_timeout=2.0,
        idle_reap=0.3,
        silence_warning=0.2,
        interrupt_timeout=0.3,
        graceful_close_timeout=0.3,
        terminate_escalation=0.2,
        shutdown_budget=1.0,
    )


@pytest.fixture
def workdir(tmp_path: Path) -> Path:
    d = tmp_path / "ws"
    d.mkdir()
    return d


@pytest.fixture
def fake_adapter_factory() -> type[FakeAdapter]:
    FakeAdapter.instances.clear()
    return FakeAdapter


@pytest.fixture
def registry(fake_adapter_factory: type[FakeAdapter]) -> AdapterRegistry:
    reg = AdapterRegistry()
    reg.register(HarnessKind.OPENCODE, fake_adapter_factory)
    return reg


@pytest.fixture
def persistence(now: datetime, workdir: Path) -> MemoryPersistence:
    store = MemoryPersistence()
    state = make_state(now=now, workdir=workdir)
    store.seed(state)
    return store
