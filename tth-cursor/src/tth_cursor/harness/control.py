"""Shared Cursor ACP initialization and configuration operations."""

from __future__ import annotations

import asyncio
from typing import Any, cast

from tth_types.enums import ErrorCode, HarnessKind, HarnessSetting
from tth_types.errors import DomainError, require_offered

from tth_cursor import __version__
from tth_cursor.acp.connection import AcpConnection
from tth_cursor.acp.jsonrpc import JsonRpcRemoteError
from tth_cursor.acp.protocol import CURSOR_ALLOWED_OUTBOUND_METHODS
from tth_cursor.acp.schemas.cursor_ext import (
    CursorSelectConfigOption,
    parse_cursor_config_options,
)
from tth_cursor.harness.compatibility import CursorReleaseRecord

CLIENT_INFO = {"name": "talktoharnesses", "version": __version__}

_JSONRPC_INTERNAL_ERROR = -32603
_SET_CONFIG_ATTEMPTS = 5
_SET_CONFIG_RETRY_DELAY = 1.0


def _map_dict(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    raw = cast(dict[object, object], cast(object, value))
    return {str(key): item for key, item in raw.items()}


async def initialize_cursor(
    connection: AcpConnection[Any],
    release: CursorReleaseRecord,
) -> dict[str, Any]:
    future, _ = await connection.request(
        "initialize",
        {
            "protocolVersion": 1,
            "clientInfo": CLIENT_INFO,
            "clientCapabilities": {
                "_meta": {
                    "parameterizedModelPicker": True,
                }
            },
        },
    )
    result = await future
    if not isinstance(result, dict):
        raise DomainError(ErrorCode.PROTOCOL_ERROR, "initialize result must be an object")
    result_map = _map_dict(cast(object, result))
    protocol = result_map.get("protocolVersion")
    if protocol != 1:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "ACP protocol version mismatch",
            details={"protocolVersion": protocol},
        )
    if protocol != release.acp_protocol_version:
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
    missing_methods = set(release.required_agent_methods) - CURSOR_ALLOWED_OUTBOUND_METHODS
    if missing_methods:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "adapter does not implement required agent methods",
            details={"missing_methods": sorted(missing_methods)},
        )
    return result_map


def find_cursor_config_option(
    options: tuple[CursorSelectConfigOption, ...],
    config_id: str,
) -> CursorSelectConfigOption | None:
    return next((option for option in options if option.id == config_id), None)


def _require_offered_value(
    option: CursorSelectConfigOption,
    value: str,
    options: tuple[CursorSelectConfigOption, ...],
) -> None:
    """Refuse a value ``option`` does not list, by the setting that configures it."""
    offered = [item.value for item in option.options]
    if option.id in {"model", "mode"}:
        require_offered(HarnessKind.CURSOR, HarnessSetting(option.id), value, offered)
        return
    # The other options are the selected model's own.
    model_option = find_cursor_config_option(options, "model")
    model = model_option.currentValue if model_option is not None else None
    if option.category == "thought_level":
        require_offered(HarnessKind.CURSOR, HarnessSetting.EFFORT, value, offered, model=model)
        return
    require_offered(
        HarnessKind.CURSOR,
        HarnessSetting.MODEL_PARAMETER,
        f"{option.id}={value}",
        (f"{option.id}={item}" for item in offered),
        model=model,
    )


async def set_cursor_config_option(
    connection: AcpConnection[Any],
    *,
    session_id: str,
    config_id: str,
    value: str,
    options: tuple[CursorSelectConfigOption, ...],
) -> tuple[CursorSelectConfigOption, ...]:
    option = find_cursor_config_option(options, config_id)
    if option is None:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "Cursor configuration option is not advertised",
            details={"config_id": config_id},
        )
    _require_offered_value(option, value, options)
    if option.currentValue == value:
        return options
    result: object = None
    for attempt in range(_SET_CONFIG_ATTEMPTS):
        try:
            future, _ = await connection.request(
                "session/set_config_option",
                {
                    "sessionId": session_id,
                    "configId": config_id,
                    "value": value,
                },
            )
            result = await future
            break
        except JsonRpcRemoteError as exc:
            # Freshly launched CLIs intermittently answer -32603 (internal
            # error) for an advertised value; only that code is retryable.
            if exc.code != _JSONRPC_INTERNAL_ERROR or attempt == _SET_CONFIG_ATTEMPTS - 1:
                raise DomainError(
                    ErrorCode.PROVIDER_INCOMPATIBLE,
                    "Cursor rejected configuration option",
                    details={"config_id": config_id, "value": value, "remote_code": exc.code},
                ) from exc
            await asyncio.sleep(_SET_CONFIG_RETRY_DELAY)
    new_options = parse_cursor_config_options(result)
    updated = find_cursor_config_option(new_options, config_id)
    if updated is None or updated.currentValue != value:
        raise DomainError(
            ErrorCode.PROTOCOL_ERROR,
            "Cursor set_config_option response did not reflect requested value",
            details={
                "config_id": config_id,
                "requested": value,
                "currentValue": None if updated is None else updated.currentValue,
            },
        )
    return new_options
