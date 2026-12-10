"""What Codex's sign-in output asks of the user."""

from __future__ import annotations

from tth_types.logins import parse_login_interaction

from tth_codex import login

# As the CLI printed it on 2026-12-09, escape sequences removed and the
# account-specific values replaced.
_OUTPUT = (
    "\n"
    "Welcome to Codex [v0.169.0]\n"
    "OpenAI's command-line coding agent\n"
    "\n"
    "Follow these steps to sign in with ChatGPT using device code "
    "authorization:\n"
    "\n"
    "1. Open this link in your browser and sign in to your account\n"
    "   https://auth.openai.com/codex/device\n"
    "\n"
    "2. Enter this one-time code (expires in 15 minutes)\n"
    "   ABCD-12345\n"
    "\n"
    "Continue only if you started this login in Codex.\n"
)


def test_the_full_prompt_reads_as_an_interaction() -> None:
    reading = login.read(_OUTPUT)

    assert reading.interaction == {
        "type": "device_code",
        "url": "https://auth.openai.com/codex/device",
        "code": "ABCD-12345",
        # OpenAI's page refuses the code otherwise, and the CLI says nothing.
        "note": login.DEVICE_CODE_NOTE,
    }
    assert "ChatGPT's security settings" in login.DEVICE_CODE_NOTE
    assert reading.input is None
    assert not reading.terminal
    parse_login_interaction(reading.interaction)


def test_a_prompt_that_is_still_arriving_reads_as_nothing() -> None:
    assert login.read("").interaction is None
    assert (
        login.read(
            "1. Open this link in your browser and sign in to your account\n"
            "   https://auth.openai.com/codex/device\n"
            "\n"
            "2. Enter this one-time code"
        ).interaction
        is None
    )
