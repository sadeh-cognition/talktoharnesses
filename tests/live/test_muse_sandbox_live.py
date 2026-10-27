"""Opt-in live Muse Code gate through TTH-managed Docker sandboxing.

Enable with ``TALKTOHARNESSES_LIVE_MUSE_SANDBOX=1``. The fixture
configures an isolated Docker sandbox; the create/resume journey then uses
TTH's official HTTP client. TTH owns credential seeding, routing, and split
authentication.
"""

from __future__ import annotations

import os

import pytest
from tests.live.external_proxy import ContainerProxy, ProxyEnvironment, provider_environment
from tests.live.gate import run_live_gate
from tests.live.gateway_denials import ExpectedDenial
from tests.live.helpers import (
    LiveHttp,
    unique_text_prompt,
)

from talktoharnesses.domain.enums import CommandKind, CommandStatus, HarnessKind
from talktoharnesses.domain.models import HarnessConfiguration

pytestmark = pytest.mark.skipif(
    os.environ.get("TALKTOHARNESSES_LIVE_MUSE_SANDBOX") != "1",
    reason=("set TALKTOHARNESSES_LIVE_MUSE_SANDBOX=1 to run the live Muse Code sandbox test"),
)


@pytest.fixture
def proxy_environment() -> ProxyEnvironment:
    return provider_environment(HarnessKind.MUSE)


async def test_live_muse_through_tth_docker_sandbox(
    live_http: LiveHttp, container_proxy: ContainerProxy
) -> None:
    await run_live_gate(
        live_http,
        configuration=HarnessConfiguration(
            kind=HarnessKind.MUSE,
            working_directory=str(live_http.workspace),
            model=os.environ.get("TALKTOHARNESSES_MUSE_MODEL"),
        ),
        question_tool="request_user_input",
        rtk="rules",
        features=frozenset({"steer", "interrupt", "multi_interaction", "mcp"}),
        # Its session journal records each run's model.
        model_evidence="native",
        # Muse 1.4.12's approvals offer neither deny nor allow for the session.
        pinned_outcomes={"deny rule": "skipped", "allow_session": "skipped"},
        min_create_interactions=0,
        min_resume_interactions=0,
        use_shell=False,
        # Muse 1.4.13 trades its login for a Meta Model API key here
        # (`KeyMintManager`). Admitted, a real key would reach the sandbox: the
        # gateway virtualizes only its token-exchange routes. Denied, Muse keeps
        # using its login and every step passes (2026-10-26).
        expected_denials=(
            ExpectedDenial("api.meta.ai", "/muse-code/key", "mints an API key", method="POST"),
        ),
        prompt_fn=unique_text_prompt,
    )
    # A native turn can finish even when its approval decision failed. Counting
    # interaction requests alone must not certify successful answer delivery.
    assert not container_proxy.query(
        "SELECT command_id FROM talktoharnesses_command "
        "WHERE json_extract(data, '$.kind') = ? AND status = ?",
        CommandKind.ANSWER_INTERACTION.value,
        CommandStatus.OUTCOME_UNKNOWN.value,
    ), "Muse approval delivery ended with an unknown native outcome"
