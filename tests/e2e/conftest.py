"""Shared fixtures for the end-to-end gates over the packaged HTTP surface."""

from __future__ import annotations

from typing import Any

import pytest
from tests.http_service import create_two_users


@pytest.fixture
def two_users(db: Any) -> tuple[Any, Any]:
    return create_two_users("owner")
