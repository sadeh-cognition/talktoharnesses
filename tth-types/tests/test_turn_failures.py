"""The failed-turn codes every split names a provider's failure with."""

from __future__ import annotations

import pytest

from tth_types.turn_failures import (
    AUTHENTICATION_FAILED,
    CREDENTIAL_UNAVAILABLE,
    MODEL_UNAVAILABLE,
    PROVIDER_ERROR,
    PROVIDER_OVERLOADED,
    PROVIDER_RATE_LIMITED,
    format_remote_error_message,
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


@pytest.mark.parametrize(
    ("http_status", "expected"),
    [
        (400, PROVIDER_ERROR),
        (401, AUTHENTICATION_FAILED),
        (403, PROVIDER_ERROR),
        (404, PROVIDER_ERROR),
    ],
)
def test_a_request_at_fault_is_not_overloaded_whatever_its_words(
    http_status: int, expected: str
) -> None:
    assert provider_failure_code("The server is overloaded", http_status=http_status) == expected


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


@pytest.mark.parametrize(
    ("message", "detail", "http_status", "expected"),
    [
        (
            "API error (status 403 Forbidden): credential_or_gateway_unavailable",
            None,
            403,
            CREDENTIAL_UNAVAILABLE,
        ),
        (
            "Internal error",
            {"error": "credential_or_gateway_unavailable", "status": 403},
            None,
            CREDENTIAL_UNAVAILABLE,
        ),
        ("credential_proxy_unsupported", None, None, CREDENTIAL_UNAVAILABLE),
        (
            "Unauthorized (401) from https://cli-chat-proxy.grok.com/v1/responses",
            None,
            None,
            AUTHENTICATION_FAILED,
        ),
        ("provider_request_failed", {"status": 401}, None, AUTHENTICATION_FAILED),
        ("OIDC token refresh failed: HTTP 400 — invalid_grant", None, 400, AUTHENTICATION_FAILED),
        (
            "provider_request_failed",
            {"error": "invalid_client", "status": 400},
            None,
            AUTHENTICATION_FAILED,
        ),
        (
            "provider_request_failed",
            {"error": "unauthorized_client", "status": 400},
            None,
            AUTHENTICATION_FAILED,
        ),
        (
            "Authentication could not be refreshed. Run `grok login` to sign in again.",
            None,
            None,
            AUTHENTICATION_FAILED,
        ),
        (
            "Your session has expired. Run `grok login` to sign in again.",
            None,
            None,
            AUTHENTICATION_FAILED,
        ),
        ("authentication_error: invalid_api_key", None, 403, AUTHENTICATION_FAILED),
        # Generic 403 (e.g. egress_denied) does not become an auth or credential error.
        ("API error (status 403 Forbidden): egress_denied", None, 403, PROVIDER_ERROR),
        # Bare 401 without HTTP context does not falsely match.
        ("failed at line 401", None, None, PROVIDER_ERROR),
    ],
)
def test_auth_and_credential_failures_are_classified(
    message: str, detail: object, http_status: int | None, expected: str
) -> None:
    assert provider_failure_code(message, detail=detail, http_status=http_status) == expected


@pytest.mark.parametrize(
    ("message", "detail", "expected"),
    [
        (
            "Internal error",
            {"details": "API error (status 403 Forbidden): credential_or_gateway_unavailable"},
            "API error (status 403 Forbidden): credential_or_gateway_unavailable",
        ),
        (
            "Internal error",
            {"error": {"type": "overloaded_error"}},
            "overloaded_error",
        ),
        (
            "Internal error",
            {"error": {"type": "overloaded_error", "message": "Overloaded"}},
            "Overloaded",
        ),
        (
            "Internal error",
            {"status": 429},
            "HTTP 429",
        ),
        (
            "Internal error",
            {"status": 502},
            "HTTP 502",
        ),
        (
            "Internal error",
            {"error": "provider_request_failed", "status": 503},
            "provider_request_failed (HTTP 503)",
        ),
        (
            "Internal error",
            {"error": "provider_request_failed", "status": 403},
            "provider_request_failed (HTTP 403)",
        ),
        (
            "Internal error",
            {"error": {"code": "model_not_found"}},
            "model_not_found",
        ),
        # Non-error metadata scalars do not become the message or shadow nested error payloads.
        (
            "Internal error",
            {"request_id": "req_123", "status": 429},
            "HTTP 429",
        ),
        (
            "Internal error",
            {"request_id": "req_123", "data": {"details": "Rate limit exceeded"}},
            "Rate limit exceeded",
        ),
        (
            "Internal error",
            {"type": "error", "data": {"details": "Rate limit exceeded"}},
            "Rate limit exceeded",
        ),
        # Depth matches _walk_detail (4 container hops before a string).
        (
            "Internal error",
            {"a": {"b": {"c": {"details": "The model is overloaded"}}}},
            "The model is overloaded",
        ),
        (
            "Internal error",
            {"a": {"b": {"c": {"d": {"details": "The model is overloaded"}}}}},
            "Internal error",
        ),
        (
            "Bad request",
            {"details": "Bad request: missing field"},
            "Bad request: missing field",
        ),
        (
            "Invalid params",
            None,
            "Invalid params",
        ),
        (
            "Prompt rejected",
            {"details": "context too long"},
            "Prompt rejected: context too long",
        ),
        (
            "API Error: 429 Too Many Requests",
            {"details": "429 Too Many Requests"},
            "API Error: 429 Too Many Requests",
        ),
        (
            "Internal error",
            None,
            "Internal error",
        ),
    ],
)
def test_format_remote_error_message_surfaces_data_detail(
    message: str, detail: object, expected: str
) -> None:
    assert format_remote_error_message(message, detail=detail) == expected
