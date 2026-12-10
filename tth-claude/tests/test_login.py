"""What Claude Code's sign-in output asks of the user."""

from __future__ import annotations

from tth_types.logins import parse_login_interaction

from tth_claude import login

# As the CLI printed it on 2026-12-09, escape sequences removed and the
# account-specific values replaced.
_OUTPUT = (
    "Opening browser to sign in\u2026\n"
    "If the browser didn't open, visit: "
    "https://claude.com/cai/oauth/authorize?code=true&client_id=abc&state=xyz\n"
    "Paste code here if prompted > "
)


def test_the_full_prompt_reads_as_an_interaction() -> None:
    reading = login.read(_OUTPUT)

    assert reading.interaction == {
        "type": "credentials",
        "url": "https://claude.com/cai/oauth/authorize?code=true&client_id=abc&state=xyz",
        "fields": [{"name": "code", "label": "Authentication code", "secret": True}],
    }
    assert reading.input is None
    assert not reading.terminal
    parse_login_interaction(reading.interaction)


def test_a_prompt_that_is_still_arriving_reads_as_nothing() -> None:
    assert login.read("").interaction is None
    assert (
        login.read(
            "Opening browser to sign in\u2026\n"
            "If the browser didn't open, visit: "
            "https://claude.com/cai/oauth/authorize?code=true&client_id=abc&state=xyz\n"
        ).interaction
        is None
    )
