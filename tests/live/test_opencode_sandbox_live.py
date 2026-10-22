"""Opt-in live OpenCode gate through TTH-managed Docker sandboxing.

Enable with ``TALKTOHARNESSES_LIVE_OPENCODE_SANDBOX=1``. The fixture configures
an isolated Docker sandbox; the create/resume journey then uses TTH's official
HTTP client. TTH owns credential seeding, routing, and split authentication.
The seeded credential is the file ``opencode auth login`` writes on the host.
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
    os.environ.get("TALKTOHARNESSES_LIVE_OPENCODE_SANDBOX") != "1",
    reason="set TALKTOHARNESSES_LIVE_OPENCODE_SANDBOX=1 to run the live OpenCode sandbox test",
)


@pytest.fixture
def proxy_environment() -> ProxyEnvironment:
    return provider_environment(HarnessKind.OPENCODE)


async def test_live_opencode_through_tth_docker_sandbox(live_http: LiveHttp) -> None:
    # Force shell tool approvals through the broker for this disposable workspace.
    (live_http.workspace / "opencode.json").write_text(
        '{\n  "permission": {\n    "bash": "ask"\n  }\n}\n',
        encoding="utf-8",
    )
    await run_live_gate(
        live_http,
        configuration=HarnessConfiguration(
            kind=HarnessKind.OPENCODE,
            working_directory=str(live_http.workspace),
            model=os.environ.get("TALKTOHARNESSES_OPENCODE_MODEL", "opencode/big-pickle"),
        ),
        question_tool="question",
        rtk="hook",
        features=frozenset({"interrupt", "multi_interaction", "mcp", "modes"}),
        model_evidence="message",
        restricted_mode=("plan", "edit"),
        min_resume_interactions=0,
    )
