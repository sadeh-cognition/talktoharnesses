"""Adapter-owned ACP allowlists and decoders for AcpConnection."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

from tth_types.enums import ErrorCode
from tth_types.errors import DomainError

from tth_cursor.acp.jsonrpc import JsonRpcNotification
from tth_cursor.acp.schemas.base import (
    ALLOWED_INBOUND_METHODS,
    ALLOWED_OUTBOUND_METHODS,
    GROK_CONTROL_NOTIFICATIONS,
    is_allowlisted_permission_request,
    is_allowlisted_session_update,
)
from tth_cursor.acp.schemas.cursor_ext import CURSOR_EXTRA_OUTBOUND_METHODS

# Cursor may call session/set_config_option; Grok must not gain that method.
CURSOR_ALLOWED_OUTBOUND_METHODS: frozenset[str] = (
    ALLOWED_OUTBOUND_METHODS | CURSOR_EXTRA_OUTBOUND_METHODS
)


SessionUpdateT = TypeVar("SessionUpdateT")

ParamsValidator = Callable[[dict[str, Any] | None], bool]


@dataclass(frozen=True, slots=True)
class AcpProtocolConfig(Generic[SessionUpdateT]):
    """Strict per-adapter ACP surface. Not a plugin registration API."""

    outbound_methods: frozenset[str]
    inbound_request_methods: frozenset[str]
    control_notifications: frozenset[str]
    parse_session_update: Callable[[JsonRpcNotification], SessionUpdateT]
    request_validators: Mapping[str, ParamsValidator]
    control_notification_prefix: str | None = None

    def is_outbound_method(self, method: str) -> bool:
        return method in self.outbound_methods

    def is_inbound_request_method(self, method: str) -> bool:
        return method in self.inbound_request_methods

    def is_control_notification(self, method: str) -> bool:
        if method in self.control_notifications:
            return True
        prefix = self.control_notification_prefix
        return bool(prefix and method.startswith(prefix))

    def is_inbound_method(self, method: str) -> bool:
        if method in self.inbound_request_methods:
            return True
        if method == "session/update":
            return True
        return self.is_control_notification(method)


def _session_update_parser(
    validator: ParamsValidator,
) -> Callable[[JsonRpcNotification], JsonRpcNotification]:
    def parse(notification: JsonRpcNotification) -> JsonRpcNotification:
        params = notification.params if isinstance(notification.params, dict) else None
        if not validator(params):
            raise DomainError(
                ErrorCode.UNSUPPORTED_NATIVE_EVENT,
                "session/update variant not allowlisted",
                details={"params": notification.params},
            )
        return notification

    return parse


def grok_acp_protocol() -> AcpProtocolConfig[JsonRpcNotification]:
    """Grok-pinned ACP allowlist (ACP v1 + grok_ext control notifications)."""
    from tth_cursor.acp.schemas.grok_ext import (
        is_allowlisted_ask_user_question,
    )

    return AcpProtocolConfig(
        outbound_methods=ALLOWED_OUTBOUND_METHODS,
        inbound_request_methods=ALLOWED_INBOUND_METHODS | {"_x.ai/ask_user_question"},
        control_notifications=GROK_CONTROL_NOTIFICATIONS,
        parse_session_update=_session_update_parser(is_allowlisted_session_update),
        request_validators={
            "session/request_permission": is_allowlisted_permission_request,
            "_x.ai/ask_user_question": is_allowlisted_ask_user_question,
        },
        # Grok emits additive `_x.ai/*` control notifications across CLI builds.
        control_notification_prefix="_x.ai/",
    )


def cursor_acp_protocol() -> AcpProtocolConfig[JsonRpcNotification]:
    """Cursor-pinned ACP allowlist (ACP v1 + cursor_ext control notifications)."""
    from tth_cursor.acp.schemas.cursor_ext import (
        CURSOR_CONTROL_NOTIFICATIONS,
        is_allowlisted_cursor_ask_question,
        is_allowlisted_cursor_permission_request,
        is_allowlisted_cursor_session_update,
        is_allowlisted_cursor_update_todos,
    )

    return AcpProtocolConfig(
        outbound_methods=CURSOR_ALLOWED_OUTBOUND_METHODS,
        inbound_request_methods=ALLOWED_INBOUND_METHODS
        | {"cursor/ask_question", "cursor/update_todos"},
        control_notifications=CURSOR_CONTROL_NOTIFICATIONS,
        parse_session_update=_session_update_parser(is_allowlisted_cursor_session_update),
        request_validators={
            "session/request_permission": is_allowlisted_cursor_permission_request,
            "cursor/ask_question": is_allowlisted_cursor_ask_question,
            "cursor/update_todos": is_allowlisted_cursor_update_todos,
        },
    )
