"""The ``turn_failed.error_code`` of a turn its model provider failed.

Every split names a provider's failure through :func:`provider_failure_code`,
so a client tells a request the provider turned away for the moment from
every other failure by the code alone and need not read the message.

A split passes what its harness reports in a structured form (an HTTP status,
the data attached to an error) and decides itself on a code the harness names
outright. The wording is read last, and only what the provider or the harness
worded: never the text of an exception the split raised itself.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import cast

# Any failure of the provider that has no more specific code.
PROVIDER_ERROR = "provider_error"
# The provider is overloaded for the moment.
PROVIDER_OVERLOADED = "provider_overloaded"
# The provider rate-limited or rejected the request for quota/usage limits (HTTP 429).
PROVIDER_RATE_LIMITED = "provider_rate_limited"
# The provider answered 404 and its reason names a model: one it does not
# serve to this account. A 404 that names no model (a wrong gateway path, a
# missing resource) keeps the split's own code.
MODEL_UNAVAILABLE = "model_unavailable"
# The provider rejected authentication (HTTP 401, expired OIDC session, invalid_grant).
AUTHENTICATION_FAILED = "authentication_failed"
# The sandbox policy gateway could not read or proxy valid host credentials.
CREDENTIAL_UNAVAILABLE = "credential_unavailable"

_HTTP_CLIENT_ERRORS = 400
_HTTP_UNAUTHORIZED = 401
_HTTP_NOT_FOUND = 404
_HTTP_TOO_MANY_REQUESTS = 429
_HTTP_OVERLOADED = 529
_HTTP_SERVER_ERRORS = 500
_HTTP_STATUS_MAX = 600
# Structured mapping keys that carry an HTTP status integer in error payloads.
HTTP_STATUS_KEYS: frozenset[str] = frozenset(
    {
        "status",
        "statusCode",
        "status_code",
        "httpStatusCode",
        "http_status_code",
        "http_status",
        "httpStatus",
    }
)

# How deep the strings of an error's attached data are looked for.
_DETAIL_DEPTH = 4

# A word's edge that an underscore does not make, so ``overloaded`` is not
# found inside ``overloaded_resolution`` or ``is_overloaded_fn``.
_START = r"(?<![a-z0-9_])"
_END = r"(?![a-z0-9_])"

# How a provider words being overloaded. Deliberately narrower than the bare
# words: "call of overloaded 'f(int)' is ambiguous" and "running at capacity
# of the context window" are other failures.
_OVERLOADED = re.compile(
    rf"""
    # An error identifier: overloaded_error, server_is_overloaded.
      {_START} (?: (?:[a-z]+_)+ overloaded (?:_error)? | overloaded_error ) {_END}
    # The whole reason, bare or as a quoted value: Overloaded, "Overloaded".
    | \A \W* overloaded \W* \Z
    | ["'] overloaded ["']
    # The status beside the word: 529 Overloaded.
    | {_START} 529 \W+ overloaded {_END}
    # A sentence about the service: "Selected model is at capacity.", "The
    # engine is currently overloaded", "Our servers are at full capacity".
    | {_START} (?:model|server|service|provider|engine|api|system)s? {_END}
      [^.!?\n]{{0,40}}?
      {_START} (?:is|are) \s+ (?: (?:currently|temporarily) \s+ )?
      (?: overloaded | at \s+ (?:full \s+)? capacity ) {_END}
      (?! \s+ of {_END} )
    """,
    re.IGNORECASE | re.VERBOSE,
)


def _http_status_pattern(code: int) -> str:
    """Regex fragment matching explicit HTTP status wording for ``code``."""
    return (
        rf"{_START} (?: HTTP | API \s+ Error: | code | (?:http_?)?status(?:_?code)? )"
        rf" (?: [\"'] \s* [:=] | \s* [:=]? ) \s* [\"']? {code} {_END}"
    )


# How a provider words a rate limit or usage-quota rejection (HTTP 429).
# Narrower than a bare "429" so line numbers, IDs, or assertions do not match.
_RATE_LIMITED = re.compile(
    rf"""
    # Structured error identifiers: rate_limit, rate_limit_error, rate_limit_exceeded,
    # too_many_requests, usage_limit_exceeded, usageLimitExceeded, RESOURCE_EXHAUSTED.
      {_START} (?:
          rate_limit(?:_error|_exceeded|ed)?
        | too_many_requests
        | usage_limit_exceeded
        | usageLimitExceeded
        | resource_exhausted
      ) {_END}
    # Explicit HTTP 429 status wording: "HTTP 429", "API Error: 429", "code 429",
    # "status_code=429", JSON `"status": 429` / `"statusCode": 429`.
    | {_http_status_pattern(_HTTP_TOO_MANY_REQUESTS)}
    # Explicit phrases from model providers and harnesses.
    | {_START} (?:
          rate [\s-]+ limit (?:ed | \s+ (?:exceeded | reached))
        | too \s+ many \s+ requests
        | hit \s+ your \s+ (?:usage \s+)? limit
        | quota \s+ exceeded
      ) {_END}
    """,
    re.IGNORECASE | re.VERBOSE,
)

# A reason that names a model: "the selected model (x)", ``model_not_found``,
# "model: x".
_NAMES_A_MODEL = re.compile(r"(?<![a-z0-9])models?(?![a-z0-9])", re.IGNORECASE)

# Gateway credential denial codes when the host login is missing, unreadable, or unsupported.
_CREDENTIAL_UNAVAILABLE = re.compile(
    rf"""
      {_START} (?:
          credential_or_gateway_unavailable
        | credential_proxy_unsupported
        | credential_missing
        | credential_expired
        | auth_file_missing
      ) {_END}
    """,
    re.IGNORECASE | re.VERBOSE,
)

# Provider authentication rejection wording (HTTP 401, expired OAuth/OIDC tokens,
# invalid API key). Narrower than a bare "401" so unrelated numbers do not match.
_AUTH_FAILED = re.compile(
    rf"""
      {_START} (?:
          invalid_grant
        | invalid_client
        | unauthorized_client
        | authentication_error
        | authentication_failed
        | invalid_api_key
        | expired_token
        | invalid_token
        | unauthenticated
      ) {_END}
    | {_http_status_pattern(_HTTP_UNAUTHORIZED)}
    | {_START} (?:
          401 \s+ unauthorized
        | unauthorized \s* \( \s* 401 \s* \)
        | authentication \s+ could \s+ not \s+ be \s+ refreshed
        | session \s+ has \s+ expired
        | sign \s+ in \s+ again
        | not \s+ authenticated
      ) {_END}
    """,
    re.IGNORECASE | re.VERBOSE,
)

# Generic JSON-RPC error titles that carry no actionable information on their own.
_GENERIC_RPC_MESSAGES = frozenset({"", "internal error", "unknown error", "server error"})
# Keys in a JSON-RPC error's ``data`` mapping most likely to carry the readable reason.
_DETAIL_TEXT_KEYS = (
    "details",
    "detail",
    "message",
    "error_description",
    "reason",
    "error",
    "code",
)
_DETAIL_FALLBACK_SKIP_KEYS = frozenset(_DETAIL_TEXT_KEYS) | HTTP_STATUS_KEYS | {"type"}


def format_remote_error_message(message: str, *, detail: object = None) -> str:
    """Combine a JSON-RPC error's ``message`` with readable detail from its ``data``.

    ACP harnesses often return a generic JSON-RPC ``-32603`` ``"Internal error"``
    while placing the real failure reason inside ``data`` (for example
    ``{"details": "API error (status 403 Forbidden): credential_or_gateway_unavailable"}``).
    When ``message`` is generic, return the extracted detail directly; when both
    carry information, append the detail unless one already includes the other.
    """
    base = message.strip()
    extracted = _extract_detail_text(detail, _DETAIL_DEPTH)
    if not extracted:
        return base or message
    base_lower = base.lower()
    extracted_lower = extracted.lower()
    if base_lower in _GENERIC_RPC_MESSAGES or base_lower in extracted_lower:
        return extracted
    if extracted_lower in base_lower:
        return base
    return f"{base}: {extracted}"


def _extract_detail_text(detail: object, depth: int) -> str | None:
    if isinstance(detail, str):
        stripped = detail.strip()
        return stripped or None
    if detail is None or depth <= 0:
        return None
    if isinstance(detail, Mapping):
        mapping = cast(Mapping[object, object], detail)
        status: int | None = None
        for key, value in mapping.items():
            if isinstance(key, str) and key in HTTP_STATUS_KEYS:
                candidate = _http_error_status(value)
                if candidate is not None:
                    status = candidate
                    break
        text: str | None = None
        for key in _DETAIL_TEXT_KEYS:
            if key in mapping:
                text = _extract_detail_text(mapping[key], depth - 1)
                if text:
                    break
        if text is None:
            for key, value in mapping.items():
                if isinstance(key, str) and key in _DETAIL_FALLBACK_SKIP_KEYS:
                    continue
                if isinstance(value, (Mapping, Sequence)) and not isinstance(
                    value, (str, bytes, bytearray)
                ):
                    text = _extract_detail_text(value, depth - 1)
                    if text:
                        break
        if text is None and "type" in mapping:
            text = _extract_detail_text(mapping["type"], depth - 1)
        if text and status is not None and str(status) not in text:
            return f"{text} (HTTP {status})"
        if text:
            return text
        if status is not None:
            return f"HTTP {status}"
        return None
    if isinstance(detail, Sequence) and not isinstance(detail, (bytes, bytearray)):
        for item in cast(Sequence[object], detail):
            text = _extract_detail_text(item, depth - 1)
            if text:
                return text
    return None


def _matches(pattern: re.Pattern[str], reasons: Sequence[str]) -> bool:
    return any(pattern.search(reason) for reason in reasons)


def provider_failure_code(
    message: str,
    *,
    detail: object = None,
    http_status: int | None = None,
    otherwise: str = PROVIDER_ERROR,
) -> str:
    """The ``error_code`` of a turn whose provider failed it with ``message``.

    ``detail`` is the data the harness attached to the error (a JSON-RPC
    error's ``data``, say), whose strings and structured HTTP status fields
    are read like the message. ``http_status`` is the status the provider
    answered with, for a harness that reports one: 429 is a rate limit
    whatever the words, 529 is an overloaded provider whatever the words, 401
    is an authentication failure, a 404 whose reason names a model is a model
    the provider does not serve, and any other status below 500 says the
    request was at fault (except gateway credential denials or explicit auth
    failures), which capacity wording does not overturn. ``otherwise`` is the
    split's code for a failure that is none of these.
    """
    reasons = [message]
    detail_status = _walk_detail(detail, _DETAIL_DEPTH, reasons)
    status = _decisive_http_status(http_status)
    if status is None:
        status = detail_status
    if status == _HTTP_TOO_MANY_REQUESTS:
        return PROVIDER_RATE_LIMITED
    if status == _HTTP_OVERLOADED:
        return PROVIDER_OVERLOADED
    if _matches(_CREDENTIAL_UNAVAILABLE, reasons):
        return CREDENTIAL_UNAVAILABLE
    if status == _HTTP_UNAUTHORIZED:
        return AUTHENTICATION_FAILED
    if status == _HTTP_NOT_FOUND:
        return MODEL_UNAVAILABLE if _matches(_NAMES_A_MODEL, reasons) else otherwise
    if _matches(_AUTH_FAILED, reasons):
        return AUTHENTICATION_FAILED
    if status is not None:
        return otherwise
    if _matches(_RATE_LIMITED, reasons):
        return PROVIDER_RATE_LIMITED
    if _matches(_OVERLOADED, reasons):
        return PROVIDER_OVERLOADED
    return otherwise


def _http_error_status(value: object) -> int | None:
    """Return ``value`` if it is an HTTP 4xx/5xx error status code."""
    if (
        isinstance(value, int)
        and not isinstance(value, bool)
        and _HTTP_CLIENT_ERRORS <= value < _HTTP_STATUS_MAX
    ):
        return value
    return None


def _decisive_http_status(value: object) -> int | None:
    """Return ``value`` if it is an HTTP status that settles classification (4xx or 529)."""
    status = _http_error_status(value)
    if status is not None and (status < _HTTP_SERVER_ERRORS or status == _HTTP_OVERLOADED):
        return status
    return None


def _walk_detail(detail: object, depth: int, strings: list[str]) -> int | None:
    """Collect strings in ``detail`` and return its first decisive HTTP status."""
    if isinstance(detail, str):
        strings.append(detail)
        return None
    if not depth:
        return None
    status: int | None = None
    if isinstance(detail, Mapping):
        mapping = cast(Mapping[object, object], detail)
        for key, value in mapping.items():
            if status is None and isinstance(key, str) and key in HTTP_STATUS_KEYS:
                status = _decisive_http_status(value)
        for value in mapping.values():
            found = _walk_detail(value, depth - 1, strings)
            if status is None:
                status = found
    elif isinstance(detail, Sequence) and not isinstance(detail, (bytes, bytearray)):
        for value in cast(Sequence[object], detail):
            found = _walk_detail(value, depth - 1, strings)
            if status is None:
                status = found
    return status
