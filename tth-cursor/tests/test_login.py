"""What Cursor's sign-in output asks of the user."""

from __future__ import annotations

from tth_types.logins import parse_login_interaction

from tth_cursor import login

# As the CLI printed it on 2026-12-09, escape sequences removed and the
# account-specific values replaced.
_OUTPUT = (
    "Starting login process...\n"
    "Authenticating with Cursor...\n"
    "Waiting for browser authentication...\n"
    "Open a browser and navigate to this link: "
    "https://cursor.com/loginDeepControl?challenge=abc_123&uuid=1-2&mode=login\n"
    "\n"
    "Press q to show a QR code to log in from another device.\n"
)


def test_the_full_prompt_reads_as_an_interaction() -> None:
    reading = login.read(_OUTPUT)

    assert reading.interaction == {
        "type": "browser",
        "url": "https://cursor.com/loginDeepControl?challenge=abc_123&uuid=1-2&mode=login",
    }
    assert reading.input is None
    assert not reading.terminal
    parse_login_interaction(reading.interaction)


def test_a_prompt_that_is_still_arriving_reads_as_nothing() -> None:
    assert login.read("").interaction is None
    assert (
        login.read(
            "Open a browser and navigate to this link: https://cursor.com/loginDeep"
        ).interaction
        is None
    )
