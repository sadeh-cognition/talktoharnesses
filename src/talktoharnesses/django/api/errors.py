"""Map domain failures to stable HTTP responses at the Ninja boundary."""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass

from django.http import HttpRequest, HttpResponse
from ninja import NinjaAPI
from ninja.errors import AuthenticationError, HttpError, ValidationError

from talktoharnesses.django.auth import (
    AUTH_FAILURE_CODE,
    AUTH_FAILURE_MESSAGE,
    AuthenticationFailed,
)
from talktoharnesses.domain.enums import ErrorCode
from talktoharnesses.domain.errors import DomainError, public_message
from talktoharnesses.domain.models import ErrorProjection

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class HttpErrorSpec:
    status: int
    retry_after: bool = False


_HTTP_400 = HttpErrorSpec(status=400)
_HTTP_403 = HttpErrorSpec(status=403)
_HTTP_404 = HttpErrorSpec(status=404)
_HTTP_409 = HttpErrorSpec(status=409)
_HTTP_422 = HttpErrorSpec(status=422)
_HTTP_503_RETRY = HttpErrorSpec(status=503, retry_after=True)

# Exhaustive mapping for every ErrorCode member: adding a new ErrorCode without
# deciding its HTTP status fails immediately at import time.
ERROR_HTTP_SPEC: dict[ErrorCode, HttpErrorSpec] = {
    ErrorCode.NOT_FOUND: _HTTP_404,
    ErrorCode.PERMISSION_DENIED: _HTTP_403,
    ErrorCode.WORKER_UNAVAILABLE: _HTTP_503_RETRY,
    ErrorCode.INVALID_SEARCH_QUERY: _HTTP_400,
    ErrorCode.SANDBOX_PATH_NOT_MOUNTED: _HTTP_400,
    ErrorCode.INVALID_CURSOR: _HTTP_422,
    ErrorCode.INVALID_STATE: _HTTP_422,
    ErrorCode.CONVERSATION_BUSY: _HTTP_409,
    ErrorCode.IDEMPOTENCY_CONFLICT: _HTTP_409,
    ErrorCode.HARNESS_IN_USE: _HTTP_409,
    ErrorCode.OPTIMISTIC_CONFLICT: _HTTP_409,
    ErrorCode.INTERACTION_ALREADY_RESOLVED: _HTTP_409,
    ErrorCode.PROVIDER_INCOMPATIBLE: _HTTP_409,
    ErrorCode.MODE_CHANGE_WHILE_ACTIVE: _HTTP_409,
    ErrorCode.QUEUED_PROMPT_NOT_EDITABLE: _HTTP_409,
    ErrorCode.NO_ACTIVE_TURN: _HTTP_409,
    ErrorCode.NO_QUEUED_PROMPT: _HTTP_409,
    ErrorCode.SANDBOX_PREPARING: _HTTP_409,
    ErrorCode.SANDBOX_UNAVAILABLE: _HTTP_409,
    ErrorCode.WORKSPACE_SETUP_FAILED: _HTTP_409,
    ErrorCode.LOGIN_IN_PROGRESS: _HTTP_409,
    ErrorCode.SANDBOX_POLICY_REQUIRED: _HTTP_409,
    ErrorCode.SANDBOX_POLICY_DENIED: _HTTP_409,
    ErrorCode.CREDENTIAL_PROXY_UNSUPPORTED: _HTTP_409,
    ErrorCode.PERSISTENCE_REQUIRED: _HTTP_409,
    ErrorCode.UNSUPPORTED_NATIVE_EVENT: _HTTP_409,
    ErrorCode.PROTOCOL_ERROR: _HTTP_409,
    ErrorCode.WORKING_DIRECTORY_NOT_FOUND: _HTTP_409,
    ErrorCode.WORKSPACE_ROOT_NOT_FOUND: _HTTP_409,
    ErrorCode.INVALID_EXECUTABLE: _HTTP_409,
    ErrorCode.EXECUTABLE_OWNER_MISMATCH: _HTTP_409,
    ErrorCode.RUNTIME_TIMEOUT: _HTTP_409,
    ErrorCode.RUNTIME_START_FAILED: _HTTP_409,
    ErrorCode.UNKNOWN_HARNESS_KIND: _HTTP_409,
    ErrorCode.DUPLICATE_REGISTRATION: _HTTP_409,
    ErrorCode.HARNESS_NOT_REGISTERED: _HTTP_409,
    ErrorCode.STALE_OWNER: _HTTP_409,
    ErrorCode.WORKER_LEASE_UNAVAILABLE: _HTTP_409,
}
assert set(ERROR_HTTP_SPEC) == set(ErrorCode), (
    f"ERROR_HTTP_SPEC missing codes: {set(ErrorCode) - set(ERROR_HTTP_SPEC)}"
)


def _json_error(
    code: str,
    message: str,
    status: int,
    *,
    retry_after: float | None = None,
) -> HttpResponse:
    body = ErrorProjection(code=code, message=message).model_dump_json()
    response = HttpResponse(body, status=status, content_type="application/json")
    if status == 401:
        response["WWW-Authenticate"] = "Bearer"
    if retry_after is not None:
        response["Retry-After"] = str(math.ceil(retry_after))
    return response


def domain_error_response(exc: DomainError) -> HttpResponse:
    """Map a DomainError to a stable HTTP body without echoing raw messages."""
    if isinstance(exc, AuthenticationFailed):
        return _json_error(AUTH_FAILURE_CODE, AUTH_FAILURE_MESSAGE, 401)
    spec = ERROR_HTTP_SPEC[exc.code]
    message = public_message(exc.code, details=exc.details)
    retry_after = exc.details.get("retry_after_seconds") if spec.retry_after else None
    return _json_error(exc.code.value, message, spec.status, retry_after=retry_after)


def register_exception_handlers(api: NinjaAPI) -> None:
    def on_auth_failed(request: HttpRequest, exc: AuthenticationFailed) -> HttpResponse:
        return _json_error(AUTH_FAILURE_CODE, AUTH_FAILURE_MESSAGE, 401)

    def on_ninja_auth(request: HttpRequest, exc: AuthenticationError) -> HttpResponse:
        return _json_error(AUTH_FAILURE_CODE, AUTH_FAILURE_MESSAGE, 401)

    def on_domain(request: HttpRequest, exc: DomainError) -> HttpResponse:
        return domain_error_response(exc)

    def on_validation(request: HttpRequest, exc: ValidationError) -> HttpResponse:
        return _json_error("validation_error", "invalid request", 422)

    def on_http(request: HttpRequest, exc: HttpError) -> HttpResponse:
        if exc.status_code == 401:
            return _json_error(AUTH_FAILURE_CODE, AUTH_FAILURE_MESSAGE, 401)
        return _json_error("http_error", "http error", exc.status_code)

    def on_unexpected(request: HttpRequest, exc: Exception) -> HttpResponse:
        logger.exception("unhandled API error")
        return _json_error("internal_error", "internal server error", 500)

    # Ninja ExcHandler typing is overly strict about exception class unions.
    api.add_exception_handler(AuthenticationFailed, on_auth_failed)  # type: ignore[arg-type]
    api.add_exception_handler(AuthenticationError, on_ninja_auth)  # type: ignore[arg-type]
    api.add_exception_handler(DomainError, on_domain)  # type: ignore[arg-type]
    api.add_exception_handler(ValidationError, on_validation)  # type: ignore[arg-type]
    api.add_exception_handler(HttpError, on_http)  # type: ignore[arg-type]
    api.add_exception_handler(Exception, on_unexpected)  # type: ignore[arg-type]
