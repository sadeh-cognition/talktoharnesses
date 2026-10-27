"""Opt-in live Codex gate through TTH-managed Docker sandboxing.

Enable with ``TALKTOHARNESSES_LIVE_CODEX_SANDBOX=1``. The fixture configures an
isolated Docker sandbox; the create/resume journey then uses TTH's official
HTTP client. TTH owns credential seeding, routing, and split authentication.
"""

from __future__ import annotations

import os

import pytest
from tests.live.external_proxy import ProxyEnvironment, provider_environment
from tests.live.gate import run_live_gate
from tests.live.helpers import LiveHttp

from talktoharnesses.domain.enums import HarnessKind
from talktoharnesses.domain.models import HarnessConfiguration

pytestmark = pytest.mark.skipif(
    os.environ.get("TALKTOHARNESSES_LIVE_CODEX_SANDBOX") != "1",
    reason="set TALKTOHARNESSES_LIVE_CODEX_SANDBOX=1 to run the live Codex sandbox test",
)


@pytest.fixture
def proxy_environment() -> ProxyEnvironment:
    return provider_environment(HarnessKind.CODEX)


async def test_live_codex_through_tth_docker_sandbox(live_http: LiveHttp) -> None:
    await run_live_gate(
        live_http,
        configuration=HarnessConfiguration(
            kind=HarnessKind.CODEX,
            working_directory=str(live_http.workspace),
            model="gpt-6-astra",
            mode="workspace_write",
        ),
        question_tool="request_user_input",
        rtk="rules",
        features=frozenset({"steer", "interrupt", "mcp", "effort", "modes"}),
        # Each turn's model and effort are in its rollout file's turn_context.
        model_evidence="native",
        effort_evidence="native",
        restricted_mode=("read_only", "shell"),
        # In read_only mode the model may not try the write at all, leaving nothing to block.
        pinned_outcomes={"restricted mode": "unverified"},
    )
