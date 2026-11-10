"""Adapter-owned ACP allowlists and decoders for AcpConnection."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from tth_antigravity.acp.schemas.antigravity_ext import ANTIGRAVITY_EXTRA_OUTBOUND_METHODS
from tth_antigravity.acp.schemas.base import (
    ALLOWED_INBOUND_METHODS,
    ALLOWED_OUTBOUND_METHODS,
    GROK_CONTROL_NOTIFICATIONS,
    is_allowlisted_permission_request,
    is_allowlisted_session_update,
)

# agy may be sent session/set_config_option and session/close.
ANTIGRAVITY_ALLOWED_OUTBOUND_METHODS: frozenset[str] = (
    ALLOWED_OUTBOUND_METHODS | ANTIGRAVITY_EXTRA_OUTBOUND_METHODS
)

ParamsValidator = Callable[[dict[str, Any] | None], bool]


@dataclass(frozen=True, slots=True)
class AcpProtocolConfig:
    """Strict per-adapter ACP surface. Not a plugin registration API."""

    outbound_methods: frozenset[str]
    inbound_request_methods: frozenset[str]
    control_notifications: frozenset[str]
    session_update_validator: ParamsValidator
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


def grok_acp_protocol() -> AcpProtocolConfig:
    """Grok-pinned ACP allowlist: the vendored connection's historical default."""
    from tth_antigravity.acp.schemas.grok_ext import (
        is_allowlisted_ask_user_question,
    )

    return AcpProtocolConfig(
        outbound_methods=ALLOWED_OUTBOUND_METHODS,
        inbound_request_methods=ALLOWED_INBOUND_METHODS | {"_x.ai/ask_user_question"},
        control_notifications=GROK_CONTROL_NOTIFICATIONS,
        session_update_validator=is_allowlisted_session_update,
        request_validators={
            "session/request_permission": is_allowlisted_permission_request,
            "_x.ai/ask_user_question": is_allowlisted_ask_user_question,
        },
        control_notification_prefix="_x.ai/",
    )


def antigravity_acp_protocol() -> AcpProtocolConfig:
    """agy-pinned ACP allowlist (ACP v1 + antigravity_ext shapes)."""
    from tth_antigravity.acp.schemas.antigravity_ext import (
        ANTIGRAVITY_CONTROL_NOTIFICATIONS,
        ANTIGRAVITY_EXTRA_INBOUND_METHODS,
        is_allowlisted_antigravity_permission_request,
        is_allowlisted_antigravity_session_update,
        is_allowlisted_elicitation_create,
    )

    return AcpProtocolConfig(
        outbound_methods=ANTIGRAVITY_ALLOWED_OUTBOUND_METHODS,
        inbound_request_methods=ALLOWED_INBOUND_METHODS | ANTIGRAVITY_EXTRA_INBOUND_METHODS,
        control_notifications=ANTIGRAVITY_CONTROL_NOTIFICATIONS,
        session_update_validator=is_allowlisted_antigravity_session_update,
        request_validators={
            "session/request_permission": is_allowlisted_antigravity_permission_request,
            "elicitation/create": is_allowlisted_elicitation_create,
        },
    )
