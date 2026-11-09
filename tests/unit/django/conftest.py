"""Shared fixtures for the Django HTTP surface tests."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from tests.http_service import install_service
from tests.worker_fixtures import mark_worker_ready

from talktoharnesses.application.service import TalkToHarnessesService
from talktoharnesses.providers.registry import AdapterRegistry


def _now() -> datetime:
    return datetime(2026, 8, 8, 16, 0, 0, tzinfo=UTC)


@pytest.fixture
def service(db: Any) -> Iterator[TalkToHarnessesService]:
    """The service the API routes use, with its worker reported ready."""
    yield from install_service(
        AdapterRegistry(), clock=_now, worker_id="test", prepare=mark_worker_ready
    )
