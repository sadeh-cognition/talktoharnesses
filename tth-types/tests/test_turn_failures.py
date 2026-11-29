"""The failed-turn codes every split names a provider's failure with."""

from __future__ import annotations

import pytest

from tth_types.turn_failures import (
    MODEL_UNAVAILABLE,
    PROVIDER_ERROR,
    PROVIDER_OVERLOADED,
    PROVIDER_RATE_LIMITED,
    provider_failure_code,
)

_MODEL_NOT_FOUND = (
    "There's an issue with the selected model (claude-x). It may not exist or "
    "you may not have access to it."
)


@pytest.mark.parametrize(
    "message",
    [
        "Selected model is at capacity. Please try a different model.",
        "Overloaded",
        "Overloaded.",
        "The server is overloaded right now",
        "The model is overloaded. Please try again later.",
        "The engine is currently overloaded, please try again later",
        "That model is currently overloaded with other requests.",
        "Our servers are currently at full capacity",
        # The Anthropic API's 529 body, as Claude Code quotes it.
        'API Error: 529 {"type":"error","error":{"type":"overloaded_error",'
        '"message":"Overloaded"}}',
        "API Error: Repeated 529 Overloaded errors",
        # A harness that surfaces only the provider's error identifier.
        "API Error: 529 overloaded_error",
        '{"type":"overloaded_error"}',
        "server_is_overloaded",
        "model_overloaded",
        '{"error":{"message":"Overloaded"}}',
    ],
)
def test_the_message_tells_an_overloaded_provider(message: str) -> None:
    assert provider_failure_code(message) == PROVIDER_OVERLOADED


@pytest.mark.parametrize(
    "message",
    [
        "provider failed",
        "",
        # The bare words in a failure that is not the provider's capacity.
        "call of overloaded 'f(int)' is ambiguous",
        "error: overloaded_resolution failed",
        "Running at capacity of the context window",
        "The model is at capacity of its context window",
        "The model is running at capacity of the context window",
        # Bare 429 or limit words that are not a provider rate limit.
        "failed at line 429",
        "rate_limit_config is missing",
    ],
)
def test_the_bare_words_do_not_name_an_overloaded_provider(message: str) -> None:
    assert provider_failure_code(message) == PROVIDER_ERROR


@pytest.mark.parametrize(
    "message",
    [
        '⚠ request failed (code 429): {"error": "provider_request_failed", "status": 429}',
        '{"error": "provider_request_failed", "status": 429}',
        '{"statusCode": "429"}',
        "API Error: 429 Too Many Requests",
        "HTTP 429",
        "status_code=429",
        '{"type":"error","error":{"type":"rate_limit_error","message":"Rate limit exceeded"}}',
        "rate_limit_exceeded",
        "rate limited",
        "You've hit your usage limit.",
        "You've hit your limit · resets 3pm",
        "RESOURCE_EXHAUSTED: quota exceeded",
        "too_many_requests",
        "usageLimitExceeded",
    ],
)
def test_the_message_tells_a_rate_limited_provider(message: str) -> None:
    assert provider_failure_code(message) == PROVIDER_RATE_LIMITED


@pytest.mark.parametrize(
    ("message", "http_status", "expected"),
    [
        ("the provider's reason", 429, PROVIDER_RATE_LIMITED),
        ("The server is overloaded", 429, PROVIDER_RATE_LIMITED),
        ("the provider's reason", 529, PROVIDER_OVERLOADED),
        ("the provider's reason", 500, PROVIDER_ERROR),
        ("the provider's reason", None, PROVIDER_ERROR),
        (_MODEL_NOT_FOUND, 404, MODEL_UNAVAILABLE),
        (
            '{"type":"error","error":{"type":"not_found_error","message":"model: x"}}',
            404,
            MODEL_UNAVAILABLE,
        ),
        ("model_not_found", 404, MODEL_UNAVAILABLE),
        # A wrong gateway path is answered 404 too, and names no model.
        ("Not Found", 404, PROVIDER_ERROR),
        ("no route for /v2/messages", 404, PROVIDER_ERROR),
        # Without the status the words alone do not name the model unavailable.
        (_MODEL_NOT_FOUND, None, PROVIDER_ERROR),
        (_MODEL_NOT_FOUND, 400, PROVIDER_ERROR),
    ],
)
def test_the_http_status_names_a_request_the_provider_turned_away(
    message: str, http_status: int | None, expected: str
) -> None:
    assert provider_failure_code(message, http_status=http_status) == expected


@pytest.mark.parametrize("http_status", [400, 401, 403, 404])
def test_a_request_at_fault_is_not_overloaded_whatever_its_words(http_status: int) -> None:
    assert provider_failure_code("The server is overloaded", http_status=http_status) == (
        PROVIDER_ERROR
    )


@pytest.mark.parametrize("http_status", [500, 502, 503])
def test_a_server_error_is_overloaded_when_its_words_say_so(http_status: int) -> None:
    assert provider_failure_code("The server is overloaded", http_status=http_status) == (
        PROVIDER_OVERLOADED
    )


@pytest.mark.parametrize("http_status", [0, 8, 14, 200, 500, 502, 503])
def test_non_decisive_status_does_not_suppress_wording_or_detail(http_status: int) -> None:
    assert (
        provider_failure_code(
            "provider_request_failed", detail={"status": 429}, http_status=http_status
        )
        == PROVIDER_RATE_LIMITED
    )
    assert (
        provider_failure_code("The server is overloaded", http_status=http_status)
        == PROVIDER_OVERLOADED
    )


@pytest.mark.parametrize(
    ("detail", "expected"),
    [
        ({"details": "The model is overloaded. Please try again later."}, PROVIDER_OVERLOADED),
        ({"error": {"type": "overloaded_error", "retry": [1, 2]}}, PROVIDER_OVERLOADED),
        ({"error": "provider_request_failed", "status": 429}, PROVIDER_RATE_LIMITED),
        ({"status": 200, "error": {"status": 429}}, PROVIDER_RATE_LIMITED),
        ({"status": 500, "error": {"status": 429}}, PROVIDER_RATE_LIMITED),
        ({"status": 400, "error": {"status": 429}}, PROVIDER_ERROR),
        ({"status_code": 429}, PROVIDER_RATE_LIMITED),
        ({"http_status_code": 429}, PROVIDER_RATE_LIMITED),
        ({"nested": {"statusCode": 429}}, PROVIDER_RATE_LIMITED),
        ({"httpStatusCode": 529}, PROVIDER_OVERLOADED),
        ({"status": 404, "message": "model foo not found"}, MODEL_UNAVAILABLE),
        ("Overloaded", PROVIDER_OVERLOADED),
        (["upstream", {"message": "Overloaded"}], PROVIDER_OVERLOADED),
        ({"details": "the prompt is too long"}, PROVIDER_ERROR),
        ({"overloaded": True, "code": 7}, PROVIDER_ERROR),
        (None, PROVIDER_ERROR),
        # Strings and status fields nested deeper than an error's data goes are not looked for.
        ({"a": {"b": {"c": {"d": {"e": "Overloaded"}}}}}, PROVIDER_ERROR),
        ({"a": {"b": {"c": {"d": {"status": 429}}}}}, PROVIDER_ERROR),
    ],
)
def test_the_data_attached_to_an_error_is_read_like_its_message(
    detail: object, expected: str
) -> None:
    assert provider_failure_code("Internal error", detail=detail) == expected


def test_the_data_attached_to_a_404_may_name_the_model() -> None:
    code = provider_failure_code(
        "Not Found", detail={"error": {"code": "model_not_found"}}, http_status=404
    )

    assert code == MODEL_UNAVAILABLE


def test_a_split_keeps_its_own_code_for_every_other_failure() -> None:
    assert provider_failure_code("bad prompt", otherwise="prompt_error") == "prompt_error"
    assert provider_failure_code("Not Found", http_status=404, otherwise="prompt_error") == (
        "prompt_error"
    )
    assert provider_failure_code("Overloaded", otherwise="prompt_error") == PROVIDER_OVERLOADED
