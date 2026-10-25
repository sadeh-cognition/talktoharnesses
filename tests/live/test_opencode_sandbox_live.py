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
from tests.live.gate import Feature, run_live_gate
from tests.live.helpers import LiveHttp

from talktoharnesses.domain.enums import HarnessKind
from talktoharnesses.domain.models import HarnessConfiguration

pytestmark = pytest.mark.skipif(
    os.environ.get("TALKTOHARNESSES_LIVE_OPENCODE_SANDBOX") != "1",
    reason="set TALKTOHARNESSES_LIVE_OPENCODE_SANDBOX=1 to run the live OpenCode sandbox test",
)


_MODEL = os.environ.get("TALKTOHARNESSES_OPENCODE_MODEL", "opencode/big-pickle")

_FEATURES: frozenset[Feature] = frozenset(
    {"steer", "interrupt", "multi_interaction", "mcp", "modes"}
)
# Capabilities a model adds to OpenCode's own: a model with variants advertises
# effort. A model not listed here adds none, so the probe check names any it does.
_MODEL_FEATURES: dict[str, frozenset[Feature]] = {
    model: frozenset({"effort"})
    for model in (
        "opencode/deepseek-v4.1-flash",
        "opencode/glm-5.3-flash",
    )
}
# A paid model's per-turn override is another paid one: the step otherwise picks
# the catalog's first other model, a free one whose rate limit stalls the turn.
_OVERRIDE_MODELS: dict[str, str] = {
    "opencode/deepseek-v4.1-flash": "opencode/glm-5.3-flash",
    "opencode/glm-5.3-flash": "opencode/deepseek-v4.1-flash",
}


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
            model=_MODEL,
        ),
        question_tool="question",
        rtk="hook",
        features=_FEATURES | _MODEL_FEATURES.get(_MODEL, frozenset()),
        model_evidence="message",
        override_model=_OVERRIDE_MODELS.get(_MODEL),
        restricted_mode=("plan", "edit"),
        # The provider of every model the gate runs, named from the refreshed catalog.
        named_providers={"opencode": "OpenCode"},
        # OpenCode's permission requests offer once, reject and cancel. Its plan
        # agent tells the model it is read-only, so a model that obeys (deepseek-
        # v4.1-flash) declines the write rather than attempting it.
        pinned_outcomes={"allow_session": "skipped", "restricted mode": "unverified"},
        min_resume_interactions=0,
    )
