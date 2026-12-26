"""Shared agy ACP session lifecycle, authentication, and configuration operations."""

from __future__ import annotations

import asyncio
import os
from typing import Any, cast

from tth_types.enums import ErrorCode, IncompatibleReason
from tth_types.errors import DomainError

from tth_antigravity import __version__
from tth_antigravity.acp.connection import AcpConnection
from tth_antigravity.acp.jsonrpc import JsonRpcRemoteError
from tth_antigravity.acp.protocol import ANTIGRAVITY_ALLOWED_OUTBOUND_METHODS
from tth_antigravity.acp.schemas.antigravity_ext import (
    AntigravitySelectConfigOption,
    parse_antigravity_config_options,
)
from tth_antigravity.harness.compatibility import AntigravityReleaseRecord

CLIENT_INFO = {"name": "talktoharnesses", "version": __version__}
SESSION_CLOSE_TIMEOUT = 5.0

# agy answers a session request with -32000 "Authentication required" when its
# silent sign-in (a cached Google login) did not succeed.
ACP_AUTH_REQUIRED = -32000
_GEMINI_API_KEY = "GEMINI_API_KEY"

_JSONRPC_INTERNAL_ERROR = -32603
_SET_CONFIG_ATTEMPTS = 5
_SET_CONFIG_RETRY_DELAY = 1.0


def _map_dict(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    raw = cast(dict[object, object], cast(object, value))
    return {str(key): item for key, item in raw.items()}


def supports_resume_session(init_result: dict[str, Any]) -> bool:
    """Whether ``agy`` advertises ``session/resume`` (reattach without history replay)."""
    capabilities = _map_dict(init_result.get("agentCapabilities"))
    sessions = _map_dict(capabilities.get("sessionCapabilities"))
    if not sessions:
        sessions = _map_dict(capabilities.get("session_capabilities"))
    return isinstance(sessions.get("resume"), dict)


def require_session_id(result: object, *, fallback: str | None = None) -> str:
    """Read a session id; session/resume may omit it and keep the requested id."""
    result_map = _map_dict(result)
    session_id = result_map.get("sessionId") or result_map.get("session_id")
    if isinstance(session_id, str) and session_id:
        return session_id
    if fallback:
        return fallback
    raise DomainError(ErrorCode.PROTOCOL_ERROR, "session result missing sessionId")


async def close_session(connection: AcpConnection[Any], session_id: str) -> None:
    """Let agy flush the conversation before the process stops."""
    future, _ = await connection.request("session/close", {"sessionId": session_id})
    await asyncio.wait_for(future, timeout=SESSION_CLOSE_TIMEOUT)


def auth_methods(init_result: dict[str, Any]) -> frozenset[str]:
    methods_obj = init_result.get("authMethods")
    if not isinstance(methods_obj, list):
        return frozenset()
    found: set[str] = set()
    for item in cast(list[object], methods_obj):
        method_id = _map_dict(item).get("id")
        if isinstance(method_id, str) and method_id:
            found.add(method_id)
    return frozenset(found)


async def initialize_antigravity(
    connection: AcpConnection[Any],
    release: AntigravityReleaseRecord,
) -> dict[str, Any]:
    future, _ = await connection.request(
        "initialize",
        {
            "protocolVersion": 1,
            "clientInfo": CLIENT_INFO,
            "clientCapabilities": {
                "fs": {"readTextFile": False, "writeTextFile": False},
                "terminal": False,
                # agy asks ask_question's questions as an elicitation form.
                "elicitation": {"form": {}},
            },
        },
    )
    result = await future
    if not isinstance(result, dict):
        raise DomainError(ErrorCode.PROTOCOL_ERROR, "initialize result must be an object")
    result_map = _map_dict(cast(object, result))
    protocol = result_map.get("protocolVersion")
    if protocol != 1 or protocol != release.acp_protocol_version:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "ACP protocol version does not match compatibility record",
            details={
                "protocolVersion": protocol,
                "expected": release.acp_protocol_version,
            },
        )
    agent_info = _map_dict(result_map.get("agentInfo"))
    if agent_info and (
        agent_info.get("name") != release.agent_name
        or agent_info.get("version") != release.cli_version
    ):
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "initialize agent identity does not match compatibility record",
            details={"agentInfo": agent_info, "release_id": release.id},
        )
    missing_methods = set(release.required_agent_methods) - ANTIGRAVITY_ALLOWED_OUTBOUND_METHODS
    if missing_methods:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "adapter does not implement required agent methods",
            details={"missing_methods": sorted(missing_methods)},
        )
    return result_map


def select_auth_method(methods: frozenset[str]) -> str:
    """The method a headless sandbox can complete: a Gemini API key.

    A Google login is never completed here (it opens a browser); a seeded
    login is used by agy's silent sign-in before ``auth_required`` is sent.
    """
    if os.environ.get(_GEMINI_API_KEY) and "gemini-api-key" in methods:
        return "gemini-api-key"
    raise DomainError(
        ErrorCode.PROVIDER_INCOMPATIBLE,
        "Antigravity credentials are unavailable; seed the sandbox from an agy login "
        "or pass GEMINI_API_KEY into the sandbox",
        details={
            "reason": IncompatibleReason.AUTHENTICATION_REQUIRED,
            "auth_methods": sorted(methods),
        },
    )


async def authenticate_antigravity(connection: AcpConnection[Any], methods: frozenset[str]) -> str:
    """Run one headless ``authenticate``; agy reads the key from GEMINI_API_KEY."""
    method_id = select_auth_method(methods)
    try:
        future, _ = await connection.request("authenticate", {"methodId": method_id})
        await future
    except JsonRpcRemoteError as exc:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "Antigravity authentication failed; refresh the sandbox agy login or GEMINI_API_KEY",
            details={
                "reason": IncompatibleReason.AUTHENTICATION_FAILED,
                "method_id": method_id,
                "remote_code": exc.code,
            },
        ) from exc
    return method_id


async def request_with_authentication(
    connection: AcpConnection[Any],
    method: str,
    params: dict[str, Any],
    *,
    methods: frozenset[str],
) -> Any:
    """Send ``method``; on ACP ``auth_required`` authenticate once and retry."""
    future, _ = await connection.request(method, params)
    try:
        return await future
    except JsonRpcRemoteError as exc:
        if exc.code != ACP_AUTH_REQUIRED:
            raise
    method_id = await authenticate_antigravity(connection, methods)
    future, _ = await connection.request(method, params)
    try:
        return await future
    except JsonRpcRemoteError as exc:
        if exc.code != ACP_AUTH_REQUIRED:
            raise
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "Antigravity still requires authentication after a headless login",
            details={
                "reason": IncompatibleReason.AUTHENTICATION_FAILED,
                "method_id": method_id,
                "remote_code": exc.code,
            },
        ) from exc


def find_config_option(
    options: tuple[AntigravitySelectConfigOption, ...],
    config_id: str,
) -> AntigravitySelectConfigOption | None:
    return next((option for option in options if option.id == config_id), None)


def require_model_option(
    options: tuple[AntigravitySelectConfigOption, ...],
) -> AntigravitySelectConfigOption:
    model_option = find_config_option(options, "model")
    if model_option is None:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "Antigravity session did not advertise a model configuration option",
        )
    return model_option


def thought_level_option(
    options: tuple[AntigravitySelectConfigOption, ...],
) -> AntigravitySelectConfigOption | None:
    """The thinking-level option, by its category: probe and adapter share it."""
    thought = [option for option in options if option.category == "thought_level"]
    if len(thought) > 1:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "Antigravity model advertised multiple thought-level options",
            details={"advertised_count": len(thought)},
        )
    return thought[0] if thought else None


async def set_config_option(
    connection: AcpConnection[Any],
    *,
    session_id: str,
    config_id: str,
    value: str,
    options: tuple[AntigravitySelectConfigOption, ...],
    skip_if_current: bool = True,
) -> tuple[AntigravitySelectConfigOption, ...]:
    option = find_config_option(options, config_id)
    if option is None:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "Antigravity configuration option is not advertised",
            details={"config_id": config_id},
        )
    advertised = tuple(item.value for item in option.options)
    if value not in advertised:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "Antigravity configuration value is not advertised",
            details={
                "config_id": config_id,
                "value": value,
                "advertised_values": list(advertised),
            },
        )
    if skip_if_current and option.currentValue == value:
        return options
    result: object = None
    for attempt in range(_SET_CONFIG_ATTEMPTS):
        try:
            future, _ = await connection.request(
                "session/set_config_option",
                {"sessionId": session_id, "configId": config_id, "value": value},
            )
            result = await future
            break
        except JsonRpcRemoteError as exc:
            if exc.code != _JSONRPC_INTERNAL_ERROR or attempt == _SET_CONFIG_ATTEMPTS - 1:
                raise DomainError(
                    ErrorCode.PROVIDER_INCOMPATIBLE,
                    "Antigravity rejected configuration option",
                    details={"config_id": config_id, "value": value, "remote_code": exc.code},
                ) from exc
            await asyncio.sleep(_SET_CONFIG_RETRY_DELAY)
    new_options = parse_antigravity_config_options(result)
    updated = find_config_option(new_options, config_id)
    if updated is None or updated.currentValue != value:
        raise DomainError(
            ErrorCode.PROTOCOL_ERROR,
            "Antigravity set_config_option response did not reflect requested value",
            details={
                "config_id": config_id,
                "requested": value,
                "currentValue": None if updated is None else updated.currentValue,
            },
        )
    return new_options
