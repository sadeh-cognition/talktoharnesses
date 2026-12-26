"""The command line every split's login module shares."""

from __future__ import annotations

import base64
import json
import sys

import pytest

from tth_prime_agent.shared.login_cli import NO_LOGOUT_STATUS, Reading, code_line, link, main


def _unused() -> str:
    raise AssertionError("no command may run")


def _run(argv: list[str], *, logout: tuple[str, ...] | None = None) -> int:
    def read(text: str) -> Reading:
        return Reading(
            interaction={"type": "browser", "url": text.strip()}, input="\r", terminal=False
        )

    return main(
        argv, executable=_unused, login=("login",), logout=logout, environment={}, read=read
    )


def test_parse_prints_the_reading_as_json(capsys: pytest.CaptureFixture[str]) -> None:
    text = base64.b64encode(b"https://example.test/sign-in\n").decode()

    assert _run(["parse", text]) == 0

    assert json.loads(capsys.readouterr().out) == {
        "interaction": {"type": "browser", "url": "https://example.test/sign-in"},
        "input": "\r",
        "terminal": False,
    }


@pytest.mark.parametrize("argv", [["parse"], ["parse", "not base64!"], ["login", "x"], ["other"]])
def test_a_malformed_command_line_runs_nothing(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(argv) == 2
    assert capsys.readouterr().out == ""


def test_logout_without_a_logout_command_says_so() -> None:
    assert _run(["logout"]) == NO_LOGOUT_STATUS


def test_a_link_counts_once_something_follows_it() -> None:
    assert link("Open: https://example.test/a?b=c", "Open:") is None
    assert link("Open: https://example.test/a?b=c\n", "Open:") == "https://example.test/a?b=c"
    assert link("https://example.test/early\nOpen: none", "Open:") is None
    assert link("nothing here\n", "Open:") is None


def test_a_code_counts_once_its_line_has_ended() -> None:
    assert code_line("Enter this code (expires soon)\n   ABCD-12345", "this code") is None
    assert code_line("Enter this code (expires soon)\n   ABCD-12345\n", "this code") == "ABCD-12345"
    assert code_line("ABCD-12345\nEnter this code\n", "this code") is None


def test_on_windows_the_command_waits_for_the_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tth_prime_agent.shared.login_cli.sys.platform", "win32")
    script = "import os, sys; sys.exit(int(os.environ['CODE']))"

    status = main(
        ["login"],
        executable=lambda: sys.executable,
        login=("-c", script),
        logout=None,
        environment={"CODE": "7"},
        read=lambda text: Reading(),
    )

    assert status == 7
