"""The ``talktoharnesses_login`` management command."""

from __future__ import annotations

import sys

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from tth_types.enums import HarnessKind

from talktoharnesses.remote.local_splits import LocalSplits


@pytest.fixture
def signs_in_with(monkeypatch: pytest.MonkeyPatch) -> list[HarnessKind]:
    """The kinds asked for; the stand-in CLI ends with the code in ``CODE``."""
    kinds: list[HarnessKind] = []

    def login_command(self: LocalSplits, kind: HarnessKind) -> tuple[list[str], dict[str, str]]:
        kinds.append(kind)
        code = "3" if kind is HarnessKind.CODEX else "0"
        return [sys.executable, "-c", f"raise SystemExit({code})"], {}

    monkeypatch.setattr(LocalSplits, "login_command", login_command)
    monkeypatch.setenv("TTH_SANDBOX_BACKEND", "none")
    return kinds


def test_it_runs_the_kinds_own_login(signs_in_with: list[HarnessKind]) -> None:
    call_command("talktoharnesses_login", "prime-agent")
    assert signs_in_with == [HarnessKind.PRIME_AGENT]


def test_a_failed_sign_in_is_an_error(signs_in_with: list[HarnessKind]) -> None:
    with pytest.raises(CommandError, match="codex sign-in ended with exit code 3"):
        call_command("talktoharnesses_login", "codex")


def test_with_sandboxes_or_an_unknown_kind_nothing_runs(
    signs_in_with: list[HarnessKind], monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(CommandError, match="unknown harness"):
        call_command("talktoharnesses_login", "nobody")
    monkeypatch.delenv("TTH_SANDBOX_BACKEND")
    with pytest.raises(CommandError, match="sandboxes"):
        call_command("talktoharnesses_login", "claude")
    assert signs_in_with == []
