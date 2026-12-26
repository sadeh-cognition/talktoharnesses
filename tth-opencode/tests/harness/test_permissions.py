"""OpenCode asks before commands and edits unless the harness is yolo."""

from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

import pytest
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.harness import HarnessCapabilities, HarnessConfiguration
from tth_types.split_api import CreateSessionRequest

from tth_opencode import service
from tth_opencode.harness.adapter import OpenCodeAdapter
from tth_opencode.harness.compatibility import OpenCodeReleaseRecord, match_release
from tth_opencode.harness.permissions import (
    CONFIG_CONTENT_ENV,
    AgentRules,
    PermissionRule,
    asking_config_content,
)

_ALLOW_ALL = ("*", "*", "allow")


def _content(*rules: tuple[str, str, str], inherited: str | None = None) -> dict[str, Any]:
    ruleset = tuple(
        PermissionRule(permission=permission, pattern=pattern, action=action)
        for permission, pattern, action in rules
    )
    return json.loads(asking_config_content({"build": ruleset}, inherited))


def _rules(*rules: tuple[str, str, str]) -> dict[str, list[tuple[str, str]]]:
    permission = _content(*rules)["agent"]["build"]["permission"]
    return {key: list(patterns.items()) for key, patterns in permission.items()}


def test_what_an_agent_may_do_is_asked_first() -> None:
    assert _rules(_ALLOW_ALL) == {"bash**": [("*", "ask")], "edit**": [("*", "ask")]}


def test_a_projects_own_allow_does_not_skip_the_approval() -> None:
    rules = _rules(_ALLOW_ALL, ("bash", "*", "allow"), ("bash", "git *", "allow"))
    assert rules["bash**"] == [("*", "ask"), ("git *", "ask")]


def test_what_an_agent_is_denied_stays_denied_in_order() -> None:
    rules = _rules(
        _ALLOW_ALL,
        ("bash", "rm *", "deny"),
        ("bash", "rm -i *", "allow"),
        ("bash", "rm *", "deny"),
        ("edit", "*", "deny"),
        ("edit", ".opencode/plans/*.md", "allow"),
    )
    assert rules == {
        "bash**": [("*", "ask"), ("rm -i *", "ask"), ("rm *", "deny")],
        "edit**": [("*", "deny"), (".opencode/plans/*.md", "ask")],
    }


def test_a_rule_for_every_permission_counts_and_others_do_not() -> None:
    rules = _rules(_ALLOW_ALL, ("*", "*", "deny"), ("webfetch", "*", "allow"))
    assert rules == {"bash**": [("*", "deny")], "edit**": [("*", "deny")]}


def test_the_hosts_inline_configuration_is_kept() -> None:
    inherited = {
        "model": "a/b",
        "permission": "allow",
        "agent": {"build": {"prompt": "Hi", "permission": {"webfetch": "deny"}}},
    }
    content = _content(_ALLOW_ALL, inherited=json.dumps(inherited))
    assert content["model"] == "a/b"
    assert content["permission"] == {"*": "allow", "bash**": "ask", "edit**": "ask"}
    assert content["agent"]["build"]["prompt"] == "Hi"
    assert content["agent"]["build"]["permission"]["webfetch"] == "deny"


@pytest.mark.parametrize(
    "inherited",
    [
        "{ // a comment\n}",
        "[]",
        '{"agent": "build"}',
        '{"agent": []}',
        '{"agent": {"build": []}}',
        '{"agent": {"build": "ask"}}',
        '{"permission": 123}',
        '{"agent": {"build": {"permission": 123}}}',
    ],
)
def test_an_unreadable_inline_configuration_is_refused(inherited: str) -> None:
    with pytest.raises(DomainError) as exc:
        asking_config_content({"build": ()}, inherited)
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert CONFIG_CONTENT_ENV in exc.value.message


@pytest.mark.parametrize("yolo", [False, True])
def test_only_a_harness_without_yolo_is_told_to_ask(
    monkeypatch: pytest.MonkeyPatch, yolo: bool
) -> None:
    monkeypatch.delenv(CONFIG_CONTENT_ENV, raising=False)
    config = HarnessConfiguration(kind=HarnessKind.OPENCODE, working_directory="/tmp", yolo=yolo)
    environment = OpenCodeAdapter().build_environment(config)
    assert list(environment) == ([] if yolo else [CONFIG_CONTENT_ENV])


async def test_a_session_starts_its_server_with_the_rules_of_its_probe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    monkeypatch.delenv(CONFIG_CONTENT_ENV, raising=False)
    release = match_release("1.2.27", platform="linux")
    plan = (PermissionRule(permission="edit", pattern="*", action="deny"),)

    async def probe(
        _config: HarnessConfiguration,
    ) -> tuple[HarnessCapabilities, OpenCodeReleaseRecord, AgentRules]:
        return release.to_harness_capabilities(), release, {"plan": plan}

    def launch(*_args: object, **_kwargs: object) -> None:
        """No executable is needed: nothing is started."""

    environments: list[dict[str, str]] = []

    async def spawn(*, environment: dict[str, str], **_spec: object) -> None:
        environments.append(environment)
        raise DomainError(ErrorCode.INVALID_EXECUTABLE, "stopped at the spawn")

    monkeypatch.setattr("tth_opencode.harness.adapter.probe_opencode", probe)
    monkeypatch.setattr(service, "adapter_factory", OpenCodeAdapter)
    monkeypatch.setattr(service, "_build_launch", launch)
    monkeypatch.setattr(service, "_spawn", spawn)
    with pytest.raises(DomainError, match="stopped at the spawn"):
        await service.create_session(
            CreateSessionRequest(
                mode="start",
                conversation_id=uuid4(),
                binding_id=uuid4(),
                configuration=HarnessConfiguration(
                    kind=HarnessKind.OPENCODE, working_directory=str(tmp_path)
                ),
                adapter_version="test",
            )
        )
    (environment,) = environments
    permission = json.loads(environment[CONFIG_CONTENT_ENV])["agent"]["plan"]["permission"]
    assert permission == {"bash**": {"*": "ask"}, "edit**": {"*": "deny"}}


def test_build_environment_accepts_non_dict_mapping() -> None:
    from types import MappingProxyType

    class MappingAdapter(OpenCodeAdapter):
        def build_environment(self, config: HarnessConfiguration) -> MappingProxyType[str, str]:
            del config
            return MappingProxyType({"FOO": "bar"})

    config = HarnessConfiguration(kind=HarnessKind.OPENCODE, working_directory="/tmp")
    assert service._build_environment(MappingAdapter(), config) == {"FOO": "bar"}
