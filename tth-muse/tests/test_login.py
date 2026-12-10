"""What Muse Code's sign-in output asks of the user."""

from __future__ import annotations

from tth_types.logins import parse_login_interaction

from tth_muse import login

# As the CLI printed it on 2026-12-09, escape sequences removed and the
# account-specific values replaced.
_OUTPUT = (
    "Open this page to sign in:\n"
    "  https://auth.meta.com/oauth/device/?code=ABCD-EFGH\n"
    "confirm this code matches:\n"
    "  ABCD-EFGH\n"
    "\n"
    "Press Enter to open it in your browser:"
)


def test_the_full_prompt_reads_as_an_interaction() -> None:
    reading = login.read(_OUTPUT)

    assert reading.interaction == {
        "type": "device_code",
        "url": "https://auth.meta.com/oauth/device/?code=ABCD-EFGH",
        "code": "ABCD-EFGH",
    }
    assert reading.input == "\r"
    assert not reading.terminal
    parse_login_interaction(reading.interaction)


def test_a_prompt_that_is_still_arriving_reads_as_nothing() -> None:
    assert login.read("").interaction is None
    assert (
        login.read(
            "Open this page to sign in:\n  https://auth.meta.com/oauth/device/?code=ABCD-EFGH\n"
        ).interaction
        is None
    )
