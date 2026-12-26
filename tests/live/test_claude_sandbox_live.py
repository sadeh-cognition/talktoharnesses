"""Opt-in live Claude gate through TTH-managed Docker sandboxing.

Enable with ``TALKTOHARNESSES_LIVE_CLAUDE_SANDBOX=1``. The fixture configures
an isolated Docker sandbox; the create/resume journey then uses TTH's official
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
    unique_prompt,
)

from talktoharnesses.domain.enums import HarnessKind
from talktoharnesses.domain.models import HarnessConfiguration

pytestmark = pytest.mark.skipif(
    os.environ.get("TALKTOHARNESSES_LIVE_CLAUDE_SANDBOX") != "1",
    reason="set TALKTOHARNESSES_LIVE_CLAUDE_SANDBOX=1 to run the live Claude sandbox test",
)


def _claude_prompt(prefix: str) -> str:
    return unique_prompt(prefix, mention_permission=False)


@pytest.fixture
def proxy_environment() -> ProxyEnvironment:
    return provider_environment(HarnessKind.CLAUDE)


# What Claude Code CLI 2.1.88, 2.1.316 and 2.1.358 call besides inference; the
# gate passes with each denied (2026-10-26, 2026-10-31, 2026-11-01, 2026-12-26).
_EXPECTED_DENIALS = tuple(
    ExpectedDenial("api.anthropic.com", path, why)
    for path, why in (
        ("/api/event_logging/batch", "telemetry"),
        ("/api/event_logging/v2/batch", "telemetry (CLI 2.1.316)"),
        ("/api/claude_cli/bootstrap", "startup configuration; the CLI falls back to defaults"),
        ("/api/claude_code_grove", "an account notice check"),
        ("/api/claude_code_penguin_mode", "fast mode eligibility"),
        ("/api/oauth/organizations/*/referral/eligibility", "referral offers"),
        ("/mcp-registry/v0/servers", "the MCP registry; the gate configures its servers"),
        ("/api/directory/plugins", "the plugin directory (seen 2026-11-01); sandboxes load none"),
        ("/api/directory/server-urls", "the connector directory (CLI 2.1.358)"),
        ("/api/hello", "a connectivity check (CLI 2.1.358)"),
        ("/api/oauth/account/settings", "claude.ai account settings (CLI 2.1.358)"),
        ("/v1/mcp_servers", "claude.ai connectors; sandboxes get only configured servers"),
    )
) + (
    # The account's feature flags, admitted since 2026-11-10 for the model
    # catalog, turn this log upload on.
    ExpectedDenial("http-intake.logs.*.datadoghq.com", why="telemetry"),
)


async def test_live_claude_through_tth_docker_sandbox(live_http: LiveHttp) -> None:
    await run_live_gate(
        live_http,
        configuration=HarnessConfiguration(
            kind=HarnessKind.CLAUDE,
            working_directory=str(live_http.workspace),
        ),
        question_tool="AskUserQuestion",
        rtk="hook",
        features=frozenset({"steer", "interrupt", "multi_interaction", "mcp", "effort", "modes"}),
        model_evidence="message",
        restricted_mode=("plan", "edit"),
        # Told it is in plan mode, the model may decline the write instead of trying it
        # (CLI 2.1.88 once tried to leave plan mode, was blocked, and declined).
        pinned_outcomes={"restricted mode": "unverified"},
        expected_denials=_EXPECTED_DENIALS,
        mention_permission=False,
        prompt_fn=_claude_prompt,
    )
