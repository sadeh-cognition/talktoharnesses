"""Opt-in live Grok gate through TTH-managed Docker sandboxing.

Enable with ``TALKTOHARNESSES_LIVE_GROK_SANDBOX=1``. The fixture configures an
isolated Docker sandbox; the create/resume journey then uses TTH's official
HTTP client. TTH owns credential seeding, routing, and split authentication.
"""

from __future__ import annotations

import os

import pytest
from tests.live.external_proxy import ProxyEnvironment, provider_environment
from tests.live.gate import run_live_gate
from tests.live.gateway_denials import ExpectedDenial
from tests.live.helpers import (
    LiveHttp,
    unique_edit_prompt,
)

from talktoharnesses.domain.enums import HarnessKind
from talktoharnesses.domain.models import HarnessConfiguration

pytestmark = pytest.mark.skipif(
    os.environ.get("TALKTOHARNESSES_LIVE_GROK_SANDBOX") != "1",
    reason="set TALKTOHARNESSES_LIVE_GROK_SANDBOX=1 to run the live Grok sandbox test",
)


@pytest.fixture
def proxy_environment() -> ProxyEnvironment:
    return provider_environment(HarnessKind.GROK)


# What Grok 1.0.70 fetches besides inference; every step passes with each
# denied (2026-10-26). Its account settings would turn on session sync and
# telemetry uploads, and bundles may carry remote content.
_EXPECTED_DENIALS = tuple(
    ExpectedDenial("cli-chat-proxy.grok.com", path, why, method="GET")
    for path, why in (
        ("/v1/settings", "account settings; they would turn on session sync and telemetry"),
        ("/", "a reachability check"),
        ("/v1/bundle/archive", "remote bundles"),
        ("/v1/subagents/bundle", "remote subagent definitions"),
        ("/v1/feedback/config", "the feedback prompt's configuration"),
    )
)


async def test_live_grok_through_tth_docker_sandbox(live_http: LiveHttp) -> None:
    await run_live_gate(
        live_http,
        configuration=HarnessConfiguration(
            kind=HarnessKind.GROK,
            working_directory=str(live_http.workspace),
        ),
        question_tool="AskUserQuestion",
        rtk="rules",
        features=frozenset({"interrupt", "multi_interaction", "mcp", "effort"}),
        # Grok's session files record each turn's model and each reply's effort.
        model_evidence="native",
        effort_evidence="native",
        expected_denials=_EXPECTED_DENIALS,
    )


async def test_live_grok_yolo_edit_tool_through_tth_docker_sandbox(live_http: LiveHttp) -> None:
    """Yolo Grok still emits session/request_permission for its edit tools.

    ``--always-approve`` does not suppress the request over ACP stdio; it must
    be forwarded (with allow options) so a yolo caller can auto-approve it, not
    rejected as an unallowlisted shape.
    """
    await run_live_gate(
        live_http,
        configuration=HarnessConfiguration(
            kind=HarnessKind.GROK,
            yolo=True,
            working_directory=str(live_http.workspace),
        ),
        # The default-mode gate above covers questions and RTK.
        question_tool=None,
        rtk=None,
        features=frozenset({"interrupt", "multi_interaction", "mcp", "effort"}),
        # Grok's session files record each turn's model and each reply's effort.
        model_evidence="native",
        effort_evidence="native",
        expected_denials=_EXPECTED_DENIALS,
        prompt_fn=unique_edit_prompt,
    )
