"""Make OpenCode ask before it runs a command or changes a file.

OpenCode allows both unless its configuration says otherwise, so a harness
without ``yolo`` ran every command unasked. Its server gets, over all its other
configuration, each agent's own rules for the two permissions with ``allow``
turned into ``ask``; what an agent is denied (Plan's edits) stays denied. A
project's ``allow`` therefore does not skip the approval: TalkToHarnesses's
approval rules do that.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from fnmatch import fnmatchcase
from typing import cast

from pydantic import BaseModel, ConfigDict
from tth_types.enums import ErrorCode
from tth_types.errors import DomainError

CONFIG_CONTENT_ENV = "OPENCODE_CONFIG_CONTENT"

# ``edit`` covers every tool that writes files (edit, write, apply_patch).
_ASKED_PERMISSIONS = ("bash", "edit")


class PermissionRule(BaseModel):
    """One rule of an agent's ruleset; the last that matches decides."""

    model_config = ConfigDict(frozen=True)

    permission: str
    pattern: str
    action: str


AgentRules = Mapping[str, tuple[PermissionRule, ...]]


def _asking(permission: str, rules: tuple[PermissionRule, ...]) -> dict[str, str]:
    """``rules`` for ``permission`` as a config object, in order, asking instead of allowing."""
    asking = {"*": "ask"}
    for rule in rules:
        if not fnmatchcase(permission, rule.permission):
            continue
        if rule.pattern == "*":
            asking.clear()
        # Later rules win, so a repeated pattern moves to the end.
        asking.pop(rule.pattern, None)
        asking[rule.pattern] = "ask" if rule.action == "allow" else rule.action
    return asking


def _config_key(permission: str) -> str:
    """A key that matches only ``permission``, yet is not the one other config uses.

    OpenCode merges objects under the same key and keeps the order of the first,
    which would put a project's exceptions before the rules they are exceptions to.
    """
    return f"{permission}**"


def asking_config_content(agents: AgentRules, inherited: str | None) -> str:
    """``OPENCODE_CONFIG_CONTENT`` over ``inherited``, the value the host sets, if any."""
    config = _inherited_config(inherited)
    # Agents that appear while the server runs have no rules of their own here.
    _permission_section(config).update(
        {_config_key(permission): "ask" for permission in _ASKED_PERMISSIONS}
    )
    configured = _object_section(config, "agent")
    for name, rules in agents.items():
        _permission_section(_object_section(configured, name)).update(
            {
                _config_key(permission): _asking(permission, rules)
                for permission in _ASKED_PERMISSIONS
            }
        )
    return json.dumps(config)


def _object_section(parent: dict[str, object], key: str) -> dict[str, object]:
    """The JSON object under ``key``, initialized when absent or null; fail closed otherwise."""
    value = parent.get(key)
    if value is None:
        section: dict[str, object] = {}
        parent[key] = section
        return section
    if isinstance(value, dict):
        return cast(dict[str, object], value)
    raise DomainError(
        ErrorCode.PROVIDER_INCOMPATIBLE,
        f"{CONFIG_CONTENT_ENV} has a non-object {key!r} section, so approvals cannot be added",
    )


def _permission_section(parent: dict[str, object]) -> dict[str, object]:
    """The ``permission`` object under ``parent``; expands string shorthand."""
    value = parent.get("permission")
    if value is None:
        section: dict[str, object] = {}
        parent["permission"] = section
        return section
    if isinstance(value, dict):
        return cast(dict[str, object], value)
    if isinstance(value, str):
        section = {"*": value}
        parent["permission"] = section
        return section
    raise DomainError(
        ErrorCode.PROVIDER_INCOMPATIBLE,
        f"{CONFIG_CONTENT_ENV} has an invalid 'permission' section, so approvals cannot be added",
    )


def _inherited_config(content: str | None) -> dict[str, object]:
    if not content or not content.strip():
        return {}
    try:
        config: object = json.loads(content)
    except ValueError:
        config = None
    if not isinstance(config, dict):
        # Replacing it would drop settings, and keeping it would drop the approvals.
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            f"{CONFIG_CONTENT_ENV} is not a JSON object, so approvals cannot be added to it",
        )
    return cast(dict[str, object], config)
