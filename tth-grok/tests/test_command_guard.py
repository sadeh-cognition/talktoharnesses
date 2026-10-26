"""The Grok ``PreToolUse`` hook denies what the project command guard blocks, and fails closed."""

from __future__ import annotations

import io
import json
import re
import socket
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Any

import pytest

from tth_grok import command_guard
from tth_grok.command_guard import DENIED, DENY_EXIT, TOO_LONG, denial
from tth_grok.harness.adapter import _hook_registered


def _event(command: Any = "touch x", **extra: Any) -> dict[str, Any]:
    return {
        "hook_event_name": "PreToolUse",
        "toolName": "run_terminal_command",
        "toolInput": {"command": command},
        "toolInputTruncated": False,
        "cwd": "/workspace",
        **extra,
    }


def test_denial_asks_the_guard_with_the_command_and_its_directory() -> None:
    seen: list[tuple[str, str]] = []

    def allowed(command: str, cwd: str) -> bool:
        seen.append((command, cwd))
        return command != "touch x"

    assert denial(_event(), allowed) == DENIED
    assert denial(_event("ls"), allowed) is None
    shell_cwd = _event("ls")
    shell_cwd["toolInput"]["cwd"] = "/workspace/sub"
    assert denial(shell_cwd, allowed) is None
    assert seen == [("touch x", "/workspace"), ("ls", "/workspace"), ("ls", "/workspace/sub")]


@pytest.mark.parametrize(
    "event",
    [
        None,
        [],
        _event(command=None),
        _event(command=["touch", "x"]),
        _event(toolInputTruncated=None),
        {"toolInput": "touch x"},
        {"toolInput": {"command": "ls"}},
    ],
)
def test_denial_denies_what_it_cannot_check(event: Any) -> None:
    assert denial(event, lambda _command, _cwd: True) == DENIED


def test_a_truncated_command_is_denied_with_a_way_through() -> None:
    # Grok cuts a tool input past 128 KiB; the cut command hides its end.
    assert denial(_event(toolInputTruncated=True), lambda _command, _cwd: True) == TOO_LONG


def _run_main(
    monkeypatch: pytest.MonkeyPatch,
    stdin: str,
    allowed: bool | None,
    *,
    url: str | None = "http://check",
    policy_sandbox: bool = False,
    tmp_path: Path | None = None,
) -> tuple[Any, int, str]:
    if url is None:
        monkeypatch.delenv("TTH_COMMAND_CHECK_URL", raising=False)
    else:
        monkeypatch.setenv("TTH_COMMAND_CHECK_URL", url)
    marker = Path("/nonexistent/ca.pem")
    if policy_sandbox:
        assert tmp_path is not None
        marker = tmp_path / "ca.pem"
        marker.write_text("certificate")
    monkeypatch.setattr(command_guard, "POLICY_SANDBOX_MARKER", marker)
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))

    if allowed is not None:  # None keeps the real check

        def check(_command: str, _cwd: str) -> bool:
            return allowed

        monkeypatch.setattr(command_guard, "command_allowed", check)
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    monkeypatch.setattr("sys.stderr", err)
    code = 0
    try:
        command_guard.main()
    except SystemExit as exit_:
        code = int(exit_.code or 0)
    return json.loads(out.getvalue()), code, err.getvalue()


def _deny(reason: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def test_main_defers_an_allowed_command(monkeypatch: pytest.MonkeyPatch) -> None:
    reply, code, _err = _run_main(monkeypatch, json.dumps(_event()), allowed=True)
    assert (reply, code) == ({"decision": "defer"}, 0)


@pytest.mark.parametrize("stdin", [json.dumps(_event()), "not json", ""])
def test_main_denies_with_exit_two(monkeypatch: pytest.MonkeyPatch, stdin: str) -> None:
    reply, code, err = _run_main(monkeypatch, stdin, allowed=False)
    assert code == DENY_EXIT
    assert reply == _deny(DENIED)
    # The first stderr line is the reason for a reader that skips the JSON.
    assert err.splitlines() == [DENIED]


def test_main_names_the_way_through_for_a_truncated_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stdin = json.dumps(_event(toolInputTruncated=True))
    reply, code, err = _run_main(monkeypatch, stdin, allowed=True)
    assert (reply, code, err.splitlines()) == (_deny(TOO_LONG), DENY_EXIT, [TOO_LONG])


def test_main_defers_without_a_policy_to_enforce(monkeypatch: pytest.MonkeyPatch) -> None:
    # No check URL outside a policy sandbox means no project policy; the
    # adapter refuses a policy session without one.
    reply, code, _err = _run_main(monkeypatch, "not json", allowed=False, url=None)
    assert (reply, code) == ({"decision": "defer"}, 0)


def test_main_denies_in_a_policy_sandbox_whose_hook_lost_the_url(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Grok decides the hook's environment; a policy sandbox stays guarded when
    # the URL does not reach the hook.
    stdin = json.dumps(_event("ls"))
    reply, code, _err = _run_main(
        monkeypatch, stdin, allowed=None, url=None, policy_sandbox=True, tmp_path=tmp_path
    )
    assert (reply, code) == (_deny(DENIED), DENY_EXIT)


def test_the_hook_runs_isolated_from_its_working_directory(tmp_path: Path) -> None:
    # The model can write into the hook's working directory; a module there
    # must not replace what the hook imports.
    (tmp_path / "json.py").write_text("raise SystemExit('planted json imported')\n")
    planted = tmp_path / "tth_grok"
    planted.mkdir()
    (planted / "__init__.py").write_text("raise SystemExit('planted package imported')\n")
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
    result = subprocess.run(
        [sys.executable, *_managed_hook_args()],
        input=json.dumps(_event()),
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={"TTH_COMMAND_CHECK_URL": f"http://127.0.0.1:{port}/__tth/command-check"},
        check=False,
    )
    assert "planted" not in result.stdout + result.stderr
    assert result.returncode == DENY_EXIT
    assert json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


def _managed_config() -> str:
    """The ``/etc/grok/managed_config.toml`` the Grok image writes."""
    dockerfile = (Path(__file__).parents[1] / "Dockerfile").read_text()
    printf = re.search(r"printf '%s\\n' (.*?)> /etc/grok/managed_config\.toml", dockerfile, re.S)
    assert printf is not None
    lines = re.findall(r"'([^']*)'", printf.group(1))
    return "".join(line + "\n" for line in lines)


def _managed_hook_args() -> list[str]:
    """The interpreter arguments the Grok image registers the hook with."""
    [group] = tomllib.loads(_managed_config())["hooks"]["PreToolUse"]
    [hook] = group["hooks"]
    return hook["args"]


def test_the_image_registers_the_hook_on_grok_shell_tool() -> None:
    # Grok's PreToolUse event names its shell tool run_terminal_command (the
    # events above); the matcher names it, besides Claude's Bash alias.
    [group] = tomllib.loads(_managed_config())["hooks"]["PreToolUse"]
    assert re.fullmatch(group["matcher"], _event()["toolName"])
    assert tuple(_managed_hook_args()) == command_guard.HOOK_ARGS
    assert _hook_registered_in(_managed_config())


@pytest.mark.parametrize(
    "config",
    [
        b"\xff\xfe not utf-8",
        b"[[hooks.PreToolUse",
        b'# args = ["-I", "-m", "tth_grok.command_guard"]\n',
        b'hooks = "tth_grok.command_guard"\n',
        b'[[hooks.PreToolUse]]\nmatcher = "Write"\n[[hooks.PreToolUse.hooks]]\n'
        b'type = "command"\nargs = ["-I", "-m", "tth_grok.command_guard"]\n',
        b'[[hooks.PreToolUse]]\nmatcher = "Bash|run_terminal_command"\n'
        b'[[hooks.PreToolUse.hooks]]\ntype = "command"\nargs = ["-m", "tth_grok.command_guard"]\n',
    ],
)
def test_a_config_that_does_not_run_the_hook_on_the_shell_is_not_registered(
    config: bytes,
) -> None:
    assert not _hook_registered_in(config)


def _hook_registered_in(config: str | bytes) -> bool:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "managed_config.toml"
        if isinstance(config, str):
            path.write_text(config)
        else:
            path.write_bytes(config)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(command_guard, "MANAGED_CONFIG", path)
            return _hook_registered()
