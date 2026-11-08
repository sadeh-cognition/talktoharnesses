"""Shared fixtures for the end-to-end gates over the packaged HTTP surface."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterator
from datetime import datetime
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from talktoharnesses.application.broker import InProcessCommittedEventBroker
from talktoharnesses.application.service import TalkToHarnessesService
from talktoharnesses.django import asgi as asgi_mod
from talktoharnesses.django.asgi import reset_service_for_tests
from talktoharnesses.django.persistence import DjangoPersistence
from talktoharnesses.providers.registry import AdapterRegistry
from talktoharnesses.runtime.manager import RuntimeManager


def json_request(
    client: Client,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    **headers: str,
) -> Any:
    """Send ``payload`` as a JSON body through the Django test client."""
    request: Any = getattr(client, method)
    return request(
        path,
        data=json.dumps(payload) if payload is not None else None,
        content_type="application/json" if payload is not None else None,
        **headers,
    )


def serve(
    registry: AdapterRegistry,
    *,
    clock: Callable[[], datetime],
    worker_id: str,
    prepare: Callable[[TalkToHarnessesService], None] | None = None,
) -> Iterator[TalkToHarnessesService]:
    """Install a started service as the one the API routes use, for one test.

    ``prepare`` adjusts the service (readiness, worker state) before the
    routes can reach it.
    """
    reset_service_for_tests()
    persistence = DjangoPersistence()
    broker = InProcessCommittedEventBroker(poll_interval=10.0, keepalive_interval=30.0)
    runtime = RuntimeManager(persistence, registry, clock=clock)
    svc = TalkToHarnessesService(persistence, registry, broker, clock, runtime)
    svc._started = True  # type: ignore[attr-defined]
    svc._worker_id = worker_id  # type: ignore[attr-defined]
    if prepare is not None:
        prepare(svc)
    asgi_mod._service = svc  # type: ignore[attr-defined]
    asyncio.run(broker.start())
    yield svc
    asyncio.run(runtime.shutdown())
    asyncio.run(broker.stop())
    reset_service_for_tests()


@pytest.fixture
def two_users(db: Any) -> tuple[Any, Any]:
    User: Any = get_user_model()
    a = User.objects.create_user(username="owner-a", password="x")
    b = User.objects.create_user(username="owner-b", password="x")
    return a, b
