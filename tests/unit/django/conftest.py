"""Shared fixtures for the Django HTTP surface tests."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from tests.worker_fixtures import mark_worker_ready

from talktoharnesses.application.broker import InProcessCommittedEventBroker
from talktoharnesses.application.service import TalkToHarnessesService
from talktoharnesses.django import asgi as asgi_mod
from talktoharnesses.django.asgi import reset_service_for_tests
from talktoharnesses.django.persistence import DjangoPersistence
from talktoharnesses.providers.registry import AdapterRegistry
from talktoharnesses.runtime.manager import RuntimeManager


def _now() -> datetime:
    return datetime(2026, 8, 8, 16, 0, 0, tzinfo=UTC)


@pytest.fixture
def service(db: Any) -> Iterator[TalkToHarnessesService]:
    """The service the API routes use, with its worker reported ready."""
    reset_service_for_tests()
    persistence = DjangoPersistence()
    registry = AdapterRegistry()
    broker = InProcessCommittedEventBroker(poll_interval=10.0, keepalive_interval=30.0)
    runtime = RuntimeManager(persistence, registry, clock=_now)
    svc = TalkToHarnessesService(persistence, registry, broker, _now, runtime)
    svc._started = True  # type: ignore[attr-defined]
    svc._worker_id = "test"  # type: ignore[attr-defined]
    mark_worker_ready(svc)
    asgi_mod._service = svc  # type: ignore[attr-defined]
    yield svc
    reset_service_for_tests()
