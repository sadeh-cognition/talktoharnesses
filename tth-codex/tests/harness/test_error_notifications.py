"""Native Codex error notifications must preserve retries and terminal errors."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import pytest
from openai_codex.errors import InternalRpcError, JsonRpcError, ServerBusyError
from openai_codex.generated.v2_all import (
    AgentMessageDeltaNotification,
    ErrorNotification,
    Turn,
    TurnCompletedNotification,
    TurnError,
    TurnStatus,
)
from openai_codex.models import Notification
from tth_types.adapter import HarnessInteractionRequest
from tth_types.events import (
    AssistantMessageDeltaPayload,
    HarnessEvent,
    ProviderWarningPayload,
    TurnCompletedPayload,
    TurnFailedPayload,
)
from tth_types.turn_failures import (
    MODEL_UNAVAILABLE,
    PROVIDER_ERROR,
    PROVIDER_OVERLOADED,
    PROVIDER_RATE_LIMITED,
)

from tth_codex.harness.adapter import CodexAdapter

# Exercise the adapter's native event boundary without a live model request.


@pytest.mark.parametrize("will_retry", [True, False])
async def test_sdk_error_preserves_native_retry_and_terminal_outcome(will_retry: bool) -> None:
    adapter = CodexAdapter()
    adapter._normalizer.set_session("thread-1")
    turn_id = uuid4()
    adapter._normalizer.begin_turn(turn_id)
    error = TurnError(message="stream disconnected before completion")
    await adapter._handle_native_event(
        Notification(
            method="error",
            payload=ErrorNotification(
                error=error,
                thread_id="thread-1",
                turn_id="turn-1",
                will_retry=will_retry,
            ),
        )
    )
    warning = adapter._event_q.get_nowait()
    assert isinstance(warning, ProviderWarningPayload)
    assert warning.message == error.message
    assert warning.code == ("provider_retry" if will_retry else "provider_error")
    assert adapter._event_q.empty()

    if will_retry:
        await adapter._handle_native_event(
            Notification(
                method="item/agentMessage/delta",
                payload=AgentMessageDeltaNotification(
                    delta="Recovered", item_id="item-1", thread_id="thread-1", turn_id="turn-1"
                ),
            )
        )
    completed = Notification(
        method="turn/completed",
        payload=TurnCompletedNotification(
            thread_id="thread-1",
            turn=Turn(
                id="turn-1",
                items=[],
                items_view=None,
                status=TurnStatus.completed if will_retry else TurnStatus.failed,
                error=None if will_retry else error,
            ),
        ),
    )
    await adapter._handle_native_event(completed)
    await adapter._handle_native_event(completed)
    events: list[HarnessEvent | HarnessInteractionRequest | None] = []
    while not adapter._event_q.empty():
        events.append(adapter._event_q.get_nowait())
    terminals = [e for e in events if isinstance(e, (TurnCompletedPayload, TurnFailedPayload))]
    assert len(terminals) == 1
    terminal = terminals[0]
    assert terminal.turn_id == turn_id
    if will_retry:
        assert isinstance(terminal, TurnCompletedPayload)
        assert any(
            isinstance(e, AssistantMessageDeltaPayload) and e.text == "Recovered" for e in events
        )
    else:
        assert isinstance(terminal, TurnFailedPayload)
        assert terminal.error_code == PROVIDER_ERROR
        assert terminal.message == error.message


def _failed_turn(error: dict[str, Any]) -> Notification:
    return Notification(
        method="turn/completed",
        payload=TurnCompletedNotification(
            thread_id="thread-1",
            turn=Turn(
                id="turn-1",
                items=[],
                items_view=None,
                status=TurnStatus.failed,
                error=TurnError.model_validate(error),
            ),
        ),
    )


def _failed(adapter: CodexAdapter) -> TurnFailedPayload:
    events: list[HarnessEvent | HarnessInteractionRequest | None] = []
    while not adapter._event_q.empty():
        events.append(adapter._event_q.get_nowait())
    (failed,) = [e for e in events if isinstance(e, TurnFailedPayload)]
    return failed


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        # Run 117's failure: only the provider's words name it.
        (
            {"message": "Selected model is at capacity. Please try a different model."},
            PROVIDER_OVERLOADED,
        ),
        # Codex names the failure itself, whatever the words.
        ({"message": "stream closed", "codexErrorInfo": "serverOverloaded"}, PROVIDER_OVERLOADED),
        # Codex forwards the status the provider answered with.
        (
            {
                "message": "exceeded retry limit",
                "codexErrorInfo": {"responseTooManyFailedAttempts": {"httpStatusCode": 529}},
            },
            PROVIDER_OVERLOADED,
        ),
        (
            {
                "message": "The model `gpt-x` does not exist or you do not have access to it.",
                "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 404}},
            },
            MODEL_UNAVAILABLE,
        ),
        # A status that puts the request at fault is not overturned by the words.
        (
            {
                "message": "The server is overloaded",
                "codexErrorInfo": {"responseStreamConnectionFailed": {"httpStatusCode": 400}},
            },
            PROVIDER_ERROR,
        ),
        (
            {
                "message": "The server is overloaded",
                "codexErrorInfo": {"responseStreamConnectionFailed": {"httpStatusCode": 401}},
            },
            "authentication_failed",
        ),
        (
            {
                "message": "stream closed",
                "codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": None}},
            },
            PROVIDER_ERROR,
        ),
        (
            {
                "message": "Too many requests",
                "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 429}},
            },
            PROVIDER_RATE_LIMITED,
        ),
        (
            {"message": "You've hit your usage limit.", "codexErrorInfo": "usageLimitExceeded"},
            PROVIDER_RATE_LIMITED,
        ),
        ({"message": "something else", "codexErrorInfo": "other"}, PROVIDER_ERROR),
    ],
)
async def test_failed_turn_code_names_what_codex_reports(
    error: dict[str, Any], expected: str
) -> None:
    adapter = CodexAdapter()
    adapter._normalizer.set_session("thread-1")
    adapter._normalizer.begin_turn(uuid4())

    await adapter._handle_native_event(_failed_turn(error))

    failed = _failed(adapter)
    assert failed.error_code == expected
    assert failed.message == error["message"]


async def test_failed_turn_and_warning_messages_are_redacted() -> None:
    adapter = CodexAdapter()
    adapter._normalizer.set_redaction_patterns(("SECRET",))
    adapter._normalizer.set_session("thread-1")
    adapter._normalizer.begin_turn(uuid4())
    error = TurnError(message="401 for key SECRET")

    await adapter._handle_native_event(
        Notification(
            method="error",
            payload=ErrorNotification(
                error=error, thread_id="thread-1", turn_id="turn-1", will_retry=False
            ),
        )
    )
    warning = adapter._event_q.get_nowait()
    await adapter._handle_native_event(_failed_turn({"message": error.message}))

    assert isinstance(warning, ProviderWarningPayload)
    assert warning.message == "401 for key [REDACTED]"
    assert _failed(adapter).message == "401 for key [REDACTED]"


class _FailingHandle:
    """A turn handle whose stream raises as it is read."""

    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    async def stream(self) -> AsyncIterator[Any]:
        raise self._exc
        yield  # pragma: no cover - makes this an async generator


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        # The SDK names an overloaded server from the error's data, not its words.
        (
            ServerBusyError(-32001, "try again", {"codex_error_info": "server_overloaded"}),
            PROVIDER_OVERLOADED,
        ),
        (
            JsonRpcError(-32001, "try again", {"codexErrorInfo": "server_overloaded"}),
            PROVIDER_OVERLOADED,
        ),
        (InternalRpcError(-32603, "The model is overloaded"), PROVIDER_OVERLOADED),
        (
            InternalRpcError(-32603, "Internal error", {"details": "The model is overloaded"}),
            PROVIDER_OVERLOADED,
        ),
        (JsonRpcError(-32603, "thread not found"), PROVIDER_ERROR),
        # Any other exception's text is the adapter's own, not the provider's.
        (RuntimeError("The model is overloaded"), PROVIDER_ERROR),
    ],
)
async def test_a_failed_stream_names_an_overloaded_server(exc: Exception, expected: str) -> None:
    adapter = CodexAdapter()
    adapter._normalizer.set_redaction_patterns(("SECRET",))
    adapter._normalizer.set_session("thread-1")
    turn_id = uuid4()
    adapter._normalizer.begin_turn(turn_id)

    await adapter._consume_stream(_FailingHandle(exc))

    failed = _failed(adapter)
    assert failed.turn_id == turn_id
    assert failed.error_code == expected
    assert failed.message == str(exc)


async def test_a_failed_stream_message_is_redacted() -> None:
    adapter = CodexAdapter()
    adapter._normalizer.set_redaction_patterns(("SECRET",))
    adapter._normalizer.set_session("thread-1")
    adapter._normalizer.begin_turn(uuid4())

    await adapter._consume_stream(_FailingHandle(RuntimeError("bad header SECRET")))

    assert _failed(adapter).message == "bad header [REDACTED]"
