"""Prime Agent signs in inside its own interface, shown as it is."""

from __future__ import annotations

from tth_prime_agent import login
from tth_prime_agent.shared.login_cli import Reading


def test_the_sign_in_screen_is_opened_once_the_interface_has_drawn() -> None:
    assert login.read("") == Reading(terminal=True)
    assert login.read("  \n") == Reading(terminal=True)
    assert login.read("Prime Agent 0.10.2\n> ") == Reading(terminal=True, input="/login\r")
