"""What a split's error answer, or the lack of one, reaches the proxy as."""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable

import httpx
from tth_types.enums import ErrorCode
from tth_types.errors import DomainError
from tth_types.split_api import SplitError

logger = logging.getLogger(__name__)

# Statuses a proxy in front of the split (the scope's gateway) answers with
# when it cannot get the split's own response, for example when the split
# closed a kept-alive connection just as the proxy reused it.
_PROXY_FAILURE_STATUSES = frozenset({502, 503, 504})
# The waits between attempts to deliver a turn or an answer, after an attempt
# that may not have reached the split.
DELIVERY_RETRY_DELAYS = (0.2, 0.5, 1.0, 2.0, 4.0)

# Pydantic quotes each rejected value as ``input_value=...`` before its
# ``input_type``; the field path and the error type are what diagnose drift.
_INPUT_VALUE = re.compile(r"input_value=.*(?=, input_type=)")


def _without_input_values(message: str) -> str:
    return _INPUT_VALUE.sub("input_value=<redacted>", message)


class SplitDeliveryUncertain(DomainError):
    """A request the split may not have received: the connection failed, or a
    proxy in front of the split answered instead of it."""


async def deliver_with_retries(
    post: Callable[[], Awaitable[object]],
    sleep: Callable[[float], Awaitable[None]],
    *,
    what: str,
) -> None:
    """Send a turn or an answer (``post``), again while attempts may not reach the split.

    The split replays the first attempt's outcome for a duplicate, so a lost
    acknowledgement can be retried without another native submission. Only
    :class:`SplitDeliveryUncertain` is retried: provider refusals, including
    INVALID_STATE, remain failures.

    NOT_FOUND says the split no longer holds the session, and so that its
    harness never got the request, unless an earlier attempt may have reached
    it: the delivery is then uncertain.
    """
    uncertain = False
    for delay in (*DELIVERY_RETRY_DELAYS, None):
        try:
            await post()
            return
        except SplitDeliveryUncertain as error:
            if delay is None:
                raise
            uncertain = True
            logger.warning(
                "%s may not have reached the split; retrying in %ss error=%s",
                what,
                delay,
                error.message,
            )
            await sleep(delay)
        except DomainError as error:
            if uncertain and error.code is ErrorCode.NOT_FOUND:
                raise SplitDeliveryUncertain(
                    ErrorCode.PROTOCOL_ERROR,
                    f"{what} may have reached a split session that is gone",
                    details=error.details,
                ) from error
            raise


def raise_split_error(response: httpx.Response) -> None:
    """Re-raise a split's SplitError body as a lossless DomainError.

    Codes outside ErrorCode (e.g. the split's request-validation
    ``validation_error``) still surface the split's message and details under
    PROTOCOL_ERROR so schema drift between proxy and split is diagnosable.
    """
    try:
        error = SplitError.model_validate_json(response.content)
    except ValueError:
        # The split answers every error with a SplitError body; any other
        # body came from something in front of it.
        failure = (
            SplitDeliveryUncertain
            if response.status_code in _PROXY_FAILURE_STATUSES
            else DomainError
        )
        raise failure(
            ErrorCode.PROTOCOL_ERROR,
            f"split returned HTTP {response.status_code}",
            details={"status": response.status_code},
        ) from None
    try:
        code = ErrorCode(error.code)
    except ValueError:
        # A request-validation message quotes the request (prompt, configuration),
        # and callers log this error's message, so the quoted values go here.
        message = _without_input_values(error.message)
        logger.warning(
            "split error status=%s code=%s message=%s", response.status_code, error.code, message
        )
        raise DomainError(
            ErrorCode.PROTOCOL_ERROR,
            f"split returned HTTP {response.status_code} ({error.code}): {message}",
            details={**error.details, "status": response.status_code, "split_code": error.code},
        ) from None
    # The API answers with a public message only (a probe's "protocol error"),
    # so the split's own message is logged; details can carry provider values.
    # Callers expect NOT_FOUND (closing a session the split already dropped).
    logger.log(
        logging.DEBUG if code is ErrorCode.NOT_FOUND else logging.WARNING,
        "split error status=%s code=%s message=%s",
        response.status_code,
        error.code,
        error.message,
    )
    raise DomainError(code, error.message, details=error.details)
