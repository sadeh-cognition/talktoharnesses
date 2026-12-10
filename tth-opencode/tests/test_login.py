"""OpenCode signs in through pickers, so its terminal is shown as it is."""

from __future__ import annotations

from tth_opencode import login


def test_every_output_asks_for_the_terminal() -> None:
    for text in ("", "Add credential\n  Select provider"):
        reading = login.read(text)
        assert reading.terminal
        assert reading.interaction is None
        assert reading.input is None


def test_logout_is_left_to_removing_the_login_file() -> None:
    assert login.LOGOUT is None
