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
from collections.abc import Iterator, Mapping, Sequence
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

_HTTP_NOT_FOUND = 404
_HTTP_TOO_MANY_REQUESTS = 429
_HTTP_OVERLOADED = 529
_HTTP_SERVER_ERRORS = 500
_HTTP_STATUS_KEYS = frozenset(
    {"status", "statusCode", "httpStatusCode", "http_status", "httpStatus"}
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
    # "status_code=429", "429 Too Many Requests".
    | {_START} (?: HTTP | API \s+ Error: | code | status(?:_code)? ) \s* [:=]? \s* 429 {_END}
    | {_START} 429 \W+ too \s+ many \s+ requests {_END}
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
    whatever the words, 529 is an overloaded provider whatever the words, a
    404 whose reason names a model is a model the provider does not serve,
    and any other status below 500 says the request was at fault, which the
    wording does not overturn. ``otherwise`` is the split's code for a
    failure that is none of these.
    """
    reasons = (message, *_strings(detail, _DETAIL_DEPTH))
    status = http_status if http_status is not None else _detail_http_status(detail, _DETAIL_DEPTH)
    if status == _HTTP_TOO_MANY_REQUESTS:
        return PROVIDER_RATE_LIMITED
    if status == _HTTP_OVERLOADED:
        return PROVIDER_OVERLOADED
    if status == _HTTP_NOT_FOUND:
        named = any(_NAMES_A_MODEL.search(reason) for reason in reasons)
        return MODEL_UNAVAILABLE if named else otherwise
    if status is not None and status < _HTTP_SERVER_ERRORS:
        return otherwise
    if any(_RATE_LIMITED.search(reason) for reason in reasons):
        return PROVIDER_RATE_LIMITED
    if any(_OVERLOADED.search(reason) for reason in reasons):
        return PROVIDER_OVERLOADED
    return otherwise


def _detail_http_status(detail: object, depth: int) -> int | None:
    """First structured HTTP status integer in ``detail``, down to ``depth``."""
    if isinstance(detail, Mapping):
        mapping = cast(Mapping[object, object], detail)
        for key, value in mapping.items():
            if (
                isinstance(key, str)
                and key in _HTTP_STATUS_KEYS
                and isinstance(value, int)
                and not isinstance(value, bool)
                and 100 <= value < 600
            ):
                return value
        if depth:
            for value in mapping.values():
                found = _detail_http_status(value, depth - 1)
                if found is not None:
                    return found
    elif depth and isinstance(detail, Sequence) and not isinstance(detail, (str, bytes, bytearray)):
        for value in cast(Sequence[object], detail):
            found = _detail_http_status(value, depth - 1)
            if found is not None:
                return found
    return None


def _strings(detail: object, depth: int) -> Iterator[str]:
    """Every string in ``detail``, an error's attached data, down to ``depth``."""
    if isinstance(detail, str):
        yield detail
    elif depth and isinstance(detail, Mapping):
        for value in cast(Mapping[object, object], detail).values():
            yield from _strings(value, depth - 1)
    elif depth and isinstance(detail, Sequence) and not isinstance(detail, (bytes, bytearray)):
        for value in cast(Sequence[object], detail):
            yield from _strings(value, depth - 1)
