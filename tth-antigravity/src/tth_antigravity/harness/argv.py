"""Antigravity process argument construction (no shell)."""

from __future__ import annotations


def build_antigravity_argv(*, yolo: bool = False) -> tuple[str, ...]:
    """Build argv after the resolved ``agy`` executable.

    ``agy acp`` is the CLI's ACP stdio server. Model and thinking level are
    selected through ``session/set_config_option`` after ``session/new``, not
    through flags. Telemetry is off: the sandbox gateway denies its endpoints.
    When ``yolo`` is true, every tool permission is approved by the CLI itself.
    """
    argv = ("acp", "--disable-telemetry")
    if yolo:
        return (*argv, "--dangerously-skip-permissions")
    return argv
