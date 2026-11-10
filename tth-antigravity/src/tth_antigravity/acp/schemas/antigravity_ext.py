"""Antigravity (``agy acp``) ACP extension allowlists, schemas, and validators.

Shapes here were captured from agy 1.4.12's ACP server (``agy acp``):

* ``tool_call`` / ``tool_call_update`` carry agy's own ``name`` and ``args``
  next to the ACP fields, and their ``content`` is a list of ACP content or
  diff blocks rather than a string.
* ``session/request_permission`` repeats the whole ``tool_call`` update
  (``sessionUpdate`` included) as its ``toolCall``, with agy-native
  ``rawInput`` (``CommandLine`` for ``run_command``, ``Path`` for file tools).
* ``ask_question`` arrives as an ``elicitation/create`` form request whose
  ``requestedSchema`` has one property per question (``q1``, ``q2``, ...)
  plus an optional free-form ``<key>_other`` property.
* ``session/new``, ``session/load`` and ``session/set_config_option`` results
  carry select-typed ``configOptions`` (``model``, ``thought_level``).
"""

from __future__ import annotations

from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from tth_types.enums import ErrorCode
from tth_types.errors import DomainError

from tth_antigravity.acp.schemas.base import is_allowlisted_session_update

# Captured agy control-plane notifications. None seen on 1.4.12.
ANTIGRAVITY_CONTROL_NOTIFICATIONS: frozenset[str] = frozenset()

# agy-only outbound methods beyond the shared ACP allowlist.
ANTIGRAVITY_EXTRA_OUTBOUND_METHODS: frozenset[str] = frozenset(
    {"session/set_config_option", "session/close"}
)

# agy-only inbound requests beyond the shared ACP allowlist.
ANTIGRAVITY_EXTRA_INBOUND_METHODS: frozenset[str] = frozenset({"elicitation/create"})

_TOOL_UPDATE_KINDS: frozenset[str] = frozenset({"tool_call", "tool_call_update"})


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, populate_by_name=True)


class AntigravityToolCallUpdate(_Strict):
    """agy's ``tool_call`` / ``tool_call_update`` (ACP fields plus ``name``/``args``)."""

    sessionUpdate: Literal["tool_call", "tool_call_update"]
    toolCallId: str
    name: str | None = None
    args: Any = None
    title: str | None = None
    kind: str | None = None
    status: str | None = None
    rawInput: Any = None
    rawOutput: Any = None
    content: Any = None
    locations: Any = None
    error: str | None = None
    meta: Any | None = Field(default=None, alias="_meta")


class _ToolUpdateParams(_Strict):
    sessionId: str
    update: AntigravityToolCallUpdate
    meta: Any | None = Field(default=None, alias="_meta")


def is_allowlisted_antigravity_session_update(params: dict[str, Any] | None) -> bool:
    """Accept ACP v1 updates, with agy's tool-call variant in place of the base one."""
    if not params:
        return False
    update = params.get("update")
    kind = cast(dict[str, Any], update).get("sessionUpdate") if isinstance(update, dict) else None
    if kind in _TOOL_UPDATE_KINDS:
        try:
            _ToolUpdateParams.model_validate(params)
        except ValidationError:
            return False
        return True
    if kind == "config_option_update":
        try:
            AntigravityConfigUpdateParams.model_validate(params)
        except ValidationError:
            return False
        return True
    return is_allowlisted_session_update(params)


class AntigravityPermissionOption(_Strict):
    optionId: str
    kind: str
    name: str | None = None


class AntigravityPermissionRequestParams(_Strict):
    sessionId: str | None = None
    toolCall: AntigravityToolCallUpdate | None = None
    options: tuple[AntigravityPermissionOption, ...] = ()
    description: str | None = None

    @field_validator("options", mode="before")
    @classmethod
    def _coerce_options_tuple(cls, value: object) -> object:
        return tuple(cast(list[object], value)) if isinstance(value, list) else value


def is_allowlisted_antigravity_permission_request(params: dict[str, Any] | None) -> bool:
    if params is None:
        return False
    try:
        AntigravityPermissionRequestParams.model_validate(params)
    except ValidationError:
        return False
    return True


class ElicitationChoice(_Strict):
    const: str
    title: str


class ElicitationItems(_Strict):
    anyOf: tuple[ElicitationChoice, ...] | None = None
    oneOf: tuple[ElicitationChoice, ...] | None = None

    @field_validator("anyOf", "oneOf", mode="before")
    @classmethod
    def _coerce_tuple(cls, value: object) -> object:
        return tuple(cast(list[object], value)) if isinstance(value, list) else value


class ElicitationProperty(_Strict):
    type: Literal["string", "array"]
    title: str | None = None
    description: str | None = None
    oneOf: tuple[ElicitationChoice, ...] | None = None
    items: ElicitationItems | None = None

    @field_validator("oneOf", mode="before")
    @classmethod
    def _coerce_tuple(cls, value: object) -> object:
        return tuple(cast(list[object], value)) if isinstance(value, list) else value

    def choices(self) -> tuple[ElicitationChoice, ...]:
        if self.type == "array":
            if self.items is None:
                return ()
            return self.items.anyOf or self.items.oneOf or ()
        return self.oneOf or ()


class ElicitationSchema(_Strict):
    type: Literal["object"]
    properties: dict[str, ElicitationProperty]
    required: tuple[str, ...] = ()

    @field_validator("required", mode="before")
    @classmethod
    def _coerce_tuple(cls, value: object) -> object:
        return tuple(cast(list[object], value)) if isinstance(value, list) else value


class ElicitationCreateParams(_Strict):
    sessionId: str | None = None
    toolCallId: str | None = None
    mode: Literal["form"]
    message: str | None = None
    requestedSchema: ElicitationSchema


def is_allowlisted_elicitation_create(params: dict[str, Any] | None) -> bool:
    if params is None:
        return False
    try:
        ElicitationCreateParams.model_validate(params)
    except ValidationError:
        return False
    return True


class AntigravityConfigOptionValue(_Strict):
    """One advertised value for an agy select configuration option."""

    name: str
    value: str
    description: str | None = None


class AntigravitySelectConfigOption(_Strict):
    """agy select-typed session configuration option (camelCase ACP shape)."""

    id: str
    category: str
    type: Literal["select"]
    currentValue: str
    options: tuple[AntigravityConfigOptionValue, ...]
    name: str | None = None
    description: str | None = None

    @field_validator("options", mode="before")
    @classmethod
    def _coerce_options_tuple(cls, value: object) -> object:
        return tuple(cast(list[object], value)) if isinstance(value, list) else value


class AntigravityConfigUpdate(_Strict):
    sessionUpdate: Literal["config_option_update"]
    configOptions: list[AntigravitySelectConfigOption]
    meta: Any | None = Field(default=None, alias="_meta")


class AntigravityConfigUpdateParams(_Strict):
    sessionId: str
    update: AntigravityConfigUpdate
    meta: Any | None = Field(default=None, alias="_meta")


def decode_antigravity_session_update(params: dict[str, Any] | None) -> dict[str, Any]:
    assert params is not None  # Admission already validated the envelope.
    update = params.get("update")
    if isinstance(update, dict) and update.get("sessionUpdate") == "config_option_update":
        validated = AntigravityConfigUpdateParams.model_validate(params)
        return {
            **params,
            "update": {**update, "configOptions": tuple(validated.update.configOptions)},
        }
    return params


def parse_antigravity_config_options(
    result: object,
) -> tuple[AntigravitySelectConfigOption, ...]:
    """Strictly parse ``configOptions`` from session/new, session/load, or a setter result."""
    if not isinstance(result, dict):
        raise DomainError(
            ErrorCode.PROTOCOL_ERROR,
            "Antigravity configuration result must be an object",
        )
    raw = cast(dict[object, object], cast(object, result))
    config_options = raw.get("configOptions")
    if not isinstance(config_options, list):
        raise DomainError(
            ErrorCode.PROTOCOL_ERROR,
            "Antigravity configuration result missing configOptions list",
        )
    validated: list[AntigravitySelectConfigOption] = []
    for index, item in enumerate(cast(list[object], config_options)):
        try:
            validated.append(AntigravitySelectConfigOption.model_validate(item))
        except ValidationError as exc:
            raise DomainError(
                ErrorCode.PROTOCOL_ERROR,
                "malformed Antigravity configuration option",
                details={"index": index},
            ) from exc
    return tuple(validated)
