"""ASGI-safe request/response logging middleware."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from django.http import HttpRequest, HttpResponse
from django.test import RequestFactory
from loguru import logger as loguru_logger

from talktoharnesses.django import http_logging
from talktoharnesses.django.http_logging import (
    RequestResponseLoggingMiddleware,
    configure_logging,
)


def test_sync_get_response_returns_http_response() -> None:
    def get_response(request: HttpRequest) -> HttpResponse:
        return HttpResponse(b"ok")

    middleware = RequestResponseLoggingMiddleware(get_response)
    response = middleware(RequestFactory().get("/api/v1/harnesses?limit=100"))
    assert isinstance(response, HttpResponse)
    assert response.content == b"ok"


async def test_async_get_response_is_awaitable_like_django_asgi() -> None:
    async def get_response(request: HttpRequest) -> HttpResponse:
        return HttpResponse(b"ok")

    middleware = RequestResponseLoggingMiddleware(get_response)
    result = middleware(RequestFactory().get("/api/v1/harnesses?limit=100"))
    assert not isinstance(result, HttpResponse)
    response = await result
    assert response.content == b"ok"


def test_request_and_response_bodies_are_not_logged(monkeypatch: pytest.MonkeyPatch) -> None:
    def get_response(request: HttpRequest) -> HttpResponse:
        del request
        return HttpResponse(b'{"access":"live-jwt"}')

    debug = Mock()
    monkeypatch.setattr(loguru_logger, "debug", debug)
    middleware = RequestResponseLoggingMiddleware(get_response)
    middleware(RequestFactory().post("/api/v1/auth/token/rotate", {"refresh": "secret"}))

    logged = repr(debug.call_args_list)
    assert "secret" not in logged
    assert "live-jwt" not in logged
    assert "body=" not in logged


def test_file_logging_has_bounded_rotation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    add = Mock(side_effect=[1, 2])
    monkeypatch.setattr(loguru_logger, "remove", Mock())
    monkeypatch.setattr(loguru_logger, "add", add)

    configure_logging(log_file=tmp_path / "requests.log")

    file_options = add.call_args_list[1].kwargs
    assert file_options["rotation"] == "10 MB"
    assert file_options["retention"] == 5


def test_logged_tracebacks_never_show_variable_values(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Loguru's default (diagnose=True) prints the value of every variable on a
    # traceback line, so a credential held in a frame reached the logs.
    def reject(login: dict[str, str]) -> None:
        raise ValueError("unsupported field")

    log_file = tmp_path / "tth.log"
    sinks: list[int] = []
    add, remove = loguru_logger.add, loguru_logger.remove

    def recording_add(*args: Any, **kwargs: Any) -> int:
        sinks.append(add(*args, **kwargs))
        return sinks[-1]

    # Keep the sinks and the stdlib logging setup other tests in this process
    # rely on.
    monkeypatch.setattr(loguru_logger, "remove", Mock())
    monkeypatch.setattr(loguru_logger, "add", recording_add)
    monkeypatch.setattr(http_logging, "intercept_stdlib_logging", Mock())
    # Its own level: TTH_LOG_LEVEL in the environment must not filter the record.
    configure_logging(level="DEBUG", log_file=log_file)
    try:
        login: dict[str, str] = {"accessToken": "-".join(["live", "access", "token"])}
        try:
            reject(login)
        except ValueError:
            loguru_logger.exception("sandbox preparation failed")
    finally:
        for sink in sinks:
            remove(sink)

    assert len(sinks) == 2
    for logged in (capsys.readouterr().err, log_file.read_text()):
        assert "sandbox preparation failed" in logged
        assert "ValueError: unsupported field" in logged
        assert "reject(login)" in logged
        assert "live-access-token" not in logged


def test_stdlib_records_reach_loguru_with_attribution_and_extras(
    tmp_path: Path,
) -> None:
    from talktoharnesses.django.http_logging import intercept_stdlib_logging

    captured: list[Any] = []
    sink_id = loguru_logger.add(captured.append, level="INFO", format="{message}")
    intercept_stdlib_logging("INFO")
    try:
        stdlib_logger = logging.getLogger("talktoharnesses.tests.intercept")
        stdlib_logger.info("interrupt for %s", "conv-1", extra={"conversation_id": "conv-1"})
        stdlib_logger.debug("filtered by level")
    finally:
        loguru_logger.remove(sink_id)

    assert len(captured) == 1
    record = captured[0].record
    assert record["message"] == "interrupt for conv-1"
    assert record["name"] == __name__
    assert record["function"] == "test_stdlib_records_reach_loguru_with_attribution_and_extras"
    assert record["extra"]["stdlib_intercept"] is True
    assert record["extra"]["conversation_id"] == "conv-1"


def test_noisy_third_party_loggers_are_clamped_even_at_debug() -> None:
    from talktoharnesses.django.http_logging import NOISY_LOGGERS, intercept_stdlib_logging

    intercept_stdlib_logging("DEBUG")

    assert logging.getLogger().level == logging.DEBUG
    for name in NOISY_LOGGERS:
        assert logging.getLogger(name).level == logging.WARNING


def test_configure_logging_reads_single_level_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    add = Mock(side_effect=[1, 2])
    monkeypatch.setattr(loguru_logger, "remove", Mock())
    monkeypatch.setattr(loguru_logger, "add", add)
    monkeypatch.setenv("TTH_LOG_LEVEL", "warning")

    configure_logging(log_file=tmp_path / "requests.log")

    assert {call.kwargs["level"] for call in add.call_args_list} == {"WARNING"}
    assert logging.getLogger().level == logging.WARNING
    assert "!UTC" in add.call_args_list[0].kwargs["format"]
