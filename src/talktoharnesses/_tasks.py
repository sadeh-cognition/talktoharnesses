"""Spawn background tasks detached from any caller's request context."""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import Coroutine
from typing import Any, TypeVar

_T = TypeVar("_T")


def create_detached_task(
    coro: Coroutine[Any, Any, _T],
    *,
    name: str | None = None,
) -> asyncio.Task[_T]:
    """Start ``coro`` as a background task in a fresh ``contextvars.Context``.

    Any task that can outlive the call that started it — especially an HTTP
    request wrapped in synchronous middleware (such as OpenTelemetry's) — must
    not inherit the caller's context. Otherwise ``asgiref`` binds later
    ``sync_to_async(..., thread_sensitive=True)`` calls to that request's
    ``CurrentThreadExecutor``, which has already exited once the response is
    sent, and request trace spans leak onto long-lived background work.
    """
    return asyncio.create_task(coro, name=name, context=contextvars.Context())
