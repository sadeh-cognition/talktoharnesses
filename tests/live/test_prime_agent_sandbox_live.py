"""Opt-in live Prime Agent gate through TTH-managed Docker sandboxing.

Enable with ``TALKTOHARNESSES_LIVE_PRIME_AGENT_SANDBOX=1``. The fixture
configures an isolated Docker sandbox; the create/resume journey then uses
TTH's official HTTP client. TTH owns credential seeding, routing, and split
authentication.
"""

from __future__ import annotations

import os

import pytest
from tests.live.external_proxy import ProxyEnvironment, provider_environment
from tests.live.gate import run_live_gate
from tests.live.gateway_denials import ExpectedDenial
from tests.live.helpers import (
    LiveHttp,
    unique_text_prompt,
)

from talktoharnesses.domain.enums import HarnessKind
from talktoharnesses.domain.models import HarnessConfiguration

pytestmark = pytest.mark.skipif(
    os.environ.get("TALKTOHARNESSES_LIVE_PRIME_AGENT_SANDBOX") != "1",
    reason=(
        "set TALKTOHARNESSES_LIVE_PRIME_AGENT_SANDBOX=1 to run the live Prime Agent sandbox test"
    ),
)


@pytest.fixture
def proxy_environment() -> ProxyEnvironment:
    return provider_environment(HarnessKind.PRIME_AGENT)


async def test_live_prime_agent_through_tth_docker_sandbox(live_http: LiveHttp) -> None:
    await run_live_gate(
        live_http,
        configuration=HarnessConfiguration(
            kind=HarnessKind.PRIME_AGENT,
            working_directory=str(live_http.workspace),
            model=os.environ.get("TALKTOHARNESSES_PRIME_AGENT_MODEL"),
        ),
        # Prime Agent 0.10 loads no extensions, so it asks no structured
        # questions; it has no approvals, no RTK, and no MCP support.
        question_tool=None,
        rtk=None,
        features=frozenset({"steer", "interrupt", "effort"}),
        # Its session file names each reply's model and its thinking level.
        model_evidence="native",
        effort_evidence="native",
        approvals=False,
        min_create_interactions=0,
        min_resume_interactions=0,
        use_shell=False,
        # Prime Agent 0.10 refreshes its model and plugin catalogs from
        # PrimeIntellect-ai/prime-agent-catalog; denied, it serves the bundled
        # catalog. Its Python kernel is built into the image (no uv download).
        expected_denials=(
            ExpectedDenial("raw.githubusercontent.com", why="catalog refresh; bundled catalog"),
        ),
        prompt_fn=unique_text_prompt,
    )
