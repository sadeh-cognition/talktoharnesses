"""What Grok's sign-in output asks of the user."""

from __future__ import annotations

from tth_types.logins import parse_login_interaction

from tth_grok import login

# As the CLI printed it on 2026-12-09, escape sequences removed and the
# account-specific values replaced.
_OUTPUT = (
    "\n"
    "To sign in, open this URL in your browser:\n"
    "\n"
    "  https://accounts.x.ai/oauth2/device?user_code=ABCD-1234\n"
    "\n"
    "  (Could not open browser automatically - open the URL above manually.)\n"
    "\n"
    "Confirm this code in your browser:\n"
    "\n"
    "  ABCD-1234\n"
    "\n"
    "Only continue with a code you requested. Don't share it with anyone.\n"
    "\n"
    "Waiting for authorization...\n"
)


def test_the_full_prompt_reads_as_an_interaction() -> None:
    reading = login.read(_OUTPUT)

    assert reading.interaction == {
        "type": "device_code",
        "url": "https://accounts.x.ai/oauth2/device?user_code=ABCD-1234",
        "code": "ABCD-1234",
    }
    assert reading.input is None
    assert not reading.terminal
    parse_login_interaction(reading.interaction)


def test_a_prompt_that_is_still_arriving_reads_as_nothing() -> None:
    assert login.read("").interaction is None
    assert (
        login.read(
            "\nTo sign in, open this URL in your browser:\n\n  https://accounts.x.ai/oauth2/dev"
        ).interaction
        is None
    )
