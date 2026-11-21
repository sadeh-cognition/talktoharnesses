"""Opt-in live Antigravity (agy) gate through TTH-managed Docker sandboxing.

Enable with ``TALKTOHARNESSES_LIVE_ANTIGRAVITY_SANDBOX=1``. The fixture
configures an isolated Docker sandbox seeded from the host's agy Google login
(``~/.gemini/antigravity-cli/antigravity-oauth-token``); the create/resume
journey then uses TTH's official HTTP client. TTH owns credential seeding,
routing, and split authentication.
"""

from __future__ import annotations

import os

import pytest
from tests.live.external_proxy import ContainerProxy, ProxyEnvironment, provider_environment
from tests.live.gate import run_live_gate
from tests.live.gateway_denials import ExpectedDenial
from tests.live.helpers import LiveHttp

from talktoharnesses.domain.enums import HarnessKind
from talktoharnesses.domain.models import HarnessConfiguration

pytestmark = pytest.mark.skipif(
    os.environ.get("TALKTOHARNESSES_LIVE_ANTIGRAVITY_SANDBOX") != "1",
    reason="set TALKTOHARNESSES_LIVE_ANTIGRAVITY_SANDBOX=1 to run the live Antigravity gate",
)


@pytest.fixture
def proxy_environment() -> ProxyEnvironment:
    return provider_environment(HarnessKind.ANTIGRAVITY)


async def test_live_antigravity_through_tth_docker_sandbox(
    live_http: LiveHttp, container_proxy: ContainerProxy
) -> None:
    await run_live_gate(
        live_http,
        configuration=HarnessConfiguration(
            kind=HarnessKind.ANTIGRAVITY,
            working_directory=str(live_http.workspace),
            model=os.environ.get("TALKTOHARNESSES_ANTIGRAVITY_MODEL", "gemini-3.8-flash"),
            # agy 1.5 runs at high thinking by default (1.4.12 ran low), and at
            # high the model investigates a fresh conversation's command prompt
            # (environment, hooks, its own transcript) instead of running it.
            effort="low",
        ),
        # agy's ask_question arrives over ACP as an elicitation/create form.
        question_tool="ask_question",
        rtk="rules",
        # ACP has no mid-turn message, so steer is not published.
        features=frozenset({"effort", "interrupt", "multi_interaction", "mcp", "modes"}),
        # agy 1.5 advertises modes as an ACP `mode` configuration option. None
        # restricts by itself (plan hands its plan to an execution model that
        # edits), so the gate proves a mode is applied by its permissive effect.
        permissive_mode="accept-edits",
        # agy's conversation store records each turn's model and thinking level.
        model_evidence="native",
        effort_evidence="native",
        expected_denials=(
            # agy loads the signed-in account's avatar for its UI; nothing reads it here.
            ExpectedDenial("lh3.googleusercontent.com", why="fetches the account's avatar"),
            # agy's MCP client asks every server for OAuth protected-resource
            # metadata (RFC 9728) first; the relay needs none, and the MCP step
            # verifies with the probe denied (2026-11-01).
            ExpectedDenial(
                "tth-gateway.invalid",
                "/.well-known/oauth-protected-resource*",
                "probes the MCP relay for OAuth metadata",
                method="GET",
            ),
        ),
    )
