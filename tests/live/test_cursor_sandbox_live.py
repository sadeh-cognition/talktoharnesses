"""Opt-in live Cursor gate through TTH-managed Docker sandboxing.

Enable with ``TALKTOHARNESSES_LIVE_CURSOR_SANDBOX=1``. The fixture configures
an isolated Docker sandbox and removes ``CURSOR_API_KEY``, so the full
create/resume journey also proves host-file authentication. TTH owns
credential seeding, routing, and split authentication.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from tests.live.gate import run_live_gate
from tests.live.helpers import (
    LiveHttp,
    isolated_sandbox_environment,
)
from tests.live.report import MissingUsage

from talktoharnesses.domain.enums import HarnessKind
from talktoharnesses.domain.models import HarnessConfiguration

pytestmark = pytest.mark.skipif(
    os.environ.get("TALKTOHARNESSES_LIVE_CURSOR_SANDBOX") != "1",
    reason="set TALKTOHARNESSES_LIVE_CURSOR_SANDBOX=1 to run the live Cursor sandbox test",
)

_MODEL = "composer-2.5[fast=false]"
_MODE = "agent"


@pytest.fixture(autouse=True)
def cursor_sandbox_environment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[None]:
    with isolated_sandbox_environment(
        monkeypatch,
        tmp_path_factory,
        kind=HarnessKind.CURSOR,
        auth_environment_variable="TTH_SANDBOX_CURSOR_AUTH_FILE",
        default_auth_path=Path(".config/cursor/auth.json"),
        credential_environment_variable="CURSOR_API_KEY",
    ):
        yield


# Cursor Agent does not report token usage over ACP
# (https://forum.cursor.com/t/160395; see the Cursor notes in
# SUPPORTED_HARNESSES.md). The gate still runs every step and raises
# MissingUsage only when no step failed, so any other failure is a real one;
# strict xfail turns into a failure once Cursor sends usage, to remove this
# marker.
@pytest.mark.xfail(
    strict=True,
    raises=MissingUsage,
    reason="Cursor Agent omits token usage over ACP (forum.cursor.com/t/160395)",
)
async def test_live_cursor_through_tth_docker_sandbox(live_http: LiveHttp) -> None:
    await run_live_gate(
        live_http,
        configuration=HarnessConfiguration(
            kind=HarnessKind.CURSOR,
            working_directory=str(live_http.workspace),
            model=_MODEL,
            mode=_MODE,
        ),
        # Cursor Agent offers its model no AskQuestion tool over ACP (2026.08.11
        # in the sandbox, 2026.09.23 on a host, any model or mode); the adapter
        # still answers cursor/ask_question should Cursor start sending it.
        question_tool=None,
        rtk="hook",
        features=frozenset({"interrupt", "multi_interaction", "mcp", "modes"}),
        model_evidence=None,
        restricted_mode=("ask", "edit"),
        override_model="composer-2.5[fast=true]",
    )
