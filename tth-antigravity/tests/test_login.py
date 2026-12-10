"""What Antigravity's sign-in output asks of the user."""

from __future__ import annotations

from tth_types.logins import parse_login_interaction

from tth_antigravity import login

# As the CLI printed it on 2026-12-09, escape sequences removed and the
# account-specific values replaced.
_OUTPUT = (
    "Open this link in a browser to log in with Google:\n"
    "\n"
    "  "
    "https://accounts.google.com/o/oauth2/auth?access_type=offline&client_id=1.apps\n"
    "\n"
    "Then paste the authorization code, or the full URL of the page you land on, "
    "and press Enter:\n"
)


def test_the_full_prompt_reads_as_an_interaction() -> None:
    reading = login.read(_OUTPUT)

    assert reading.interaction == {
        "type": "credentials",
        "url": "https://accounts.google.com/o/oauth2/auth?access_type=offline&client_id=1.apps",
        "fields": [
            {
                "name": "code",
                "label": "Authorization code, or the address of the page you land on",
                "secret": True,
            }
        ],
    }
    assert reading.input is None
    assert not reading.terminal
    parse_login_interaction(reading.interaction)


def test_a_prompt_that_is_still_arriving_reads_as_nothing() -> None:
    assert login.read("").interaction is None
    assert (
        login.read(
            "Open this link in a browser to log in with Google:\n"
            "\n"
            "  "
            "https://accounts.google.com/o/oauth2/auth?access_type=offline&client_id=1.apps\n"
        ).interaction
        is None
    )
