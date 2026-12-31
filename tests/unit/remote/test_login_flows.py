"""Provider sign-ins, with the login command acted out by the test."""

from __future__ import annotations

import asyncio
import base64
import contextvars
import json
import queue
import stat
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from uuid import uuid4

import pytest
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.logins import (
    CredentialsInteraction,
    DeviceCodeInteraction,
    LoginAnswer,
    LoginField,
    LoginFlow,
    LoginOutput,
    StartLogin,
    TerminalInteraction,
)

from talktoharnesses.remote.credential_status import credential_statuses
from talktoharnesses.remote.login_flows import LoginFlows, LoginPolicy, plain_text
from talktoharnesses.remote.sandbox import SandboxConfig

_CODEX_LOGIN = json.dumps(
    {"tokens": {"access_token": "a", "refresh_token": "r", "account_id": "acct"}}
).encode()
_DEVICE_CODE = {
    "type": "device_code",
    "url": "https://auth.example.test/device",
    "code": "ABCD-12345",
}
_PASTE_CODE = {
    "type": "credentials",
    "url": "https://auth.example.test/authorize?state=x",
    "fields": [{"name": "code", "label": "Authentication code", "secret": True}],
}
_QUICK = LoginPolicy(
    lifetime=5.0,
    quiet=0.01,
    read_latest=0.05,
    terminal_after=5.0,
    file_interval=0.02,
)

Reader = Callable[[str], Mapping[str, object] | None]


class ScriptedTerminal:
    """A login command on queues: the test says what it prints and leaves behind."""

    def __init__(self, size: tuple[int, int]) -> None:
        self.size = size
        self.written: list[bytes] = []
        self.prompts: list[str] = []
        self.reader: Reader = lambda text: None
        self.file: bytes | None = None
        self.status: int | None = None
        self.closed = threading.Event()
        self._output: queue.Queue[bytes] = queue.Queue()

    def say(self, data: bytes) -> None:
        self._output.put(data)

    def end(self, status: int = 0) -> None:
        self.status = status
        self._output.put(b"")

    def read(self) -> bytes:
        return self._output.get()

    def write(self, data: bytes) -> None:
        self.written.append(data)

    def resize(self, columns: int, rows: int) -> None:
        self.size = (columns, rows)

    def read_prompt(self, text: str) -> Mapping[str, object] | None:
        self.prompts.append(text)
        return self.reader(text)

    def login_file(self) -> bytes | None:
        return self.file

    def exit_status(self) -> int | None:
        return self.status

    def close(self) -> None:
        self.closed.set()
        self._output.put(b"")


class ScriptedTerminals:
    def __init__(self) -> None:
        self.opened: list[ScriptedTerminal] = []
        self.failure: Exception | None = None
        self.logouts: list[tuple[HarnessKind, bytes]] = []
        self.logout_failure: Exception | None = None
        self.leftovers: int | Exception = 0

    def open(self, kind: HarnessKind, *, columns: int, rows: int) -> ScriptedTerminal:
        if self.failure is not None:
            raise self.failure
        terminal = ScriptedTerminal((columns, rows))
        self.opened.append(terminal)
        return terminal

    def logout(self, kind: HarnessKind, login: bytes) -> bool:
        self.logouts.append((kind, login))
        if self.logout_failure is not None:
            raise self.logout_failure
        return True

    def remove_leftovers(self) -> int:
        if isinstance(self.leftovers, Exception):
            raise self.leftovers
        return self.leftovers


class Host:
    """A proxy host with a login directory, and the flows it runs."""

    def __init__(self, root: Path, policy: LoginPolicy = _QUICK, **environ: str) -> None:
        self.environ = {"HOME": str(root / "home"), **environ}
        self.config = SandboxConfig(login_dir=str(root / "logins"))
        self.terminals = ScriptedTerminals()
        self.flows = LoginFlows(self.config, self.terminals, policy=policy, environ=self.environ)

    async def begin(
        self, kind: HarnessKind, request: StartLogin | None = None
    ) -> tuple[LoginFlow, ScriptedTerminal]:
        opened = len(self.terminals.opened)
        flow = await self.flows.begin(kind, request or StartLogin())
        assert flow.state == "starting"
        await until(lambda: len(self.terminals.opened) > opened)
        return flow, self.terminals.opened[opened]

    def get(self, flow: LoginFlow) -> LoginFlow:
        return self.flows.get(flow.kind, flow.id)

    async def reaches(self, flow: LoginFlow, state: str) -> LoginFlow:
        await until(lambda: self.get(flow).state == state)
        return self.get(flow)

    def managed(self, kind: HarnessKind) -> Path:
        managed = self.config.managed_logins()
        assert managed is not None
        return managed.file(kind)


async def until(condition: Callable[[], bool], timeout: float = 3.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        assert asyncio.get_running_loop().time() < deadline, "the condition was never met"
        await asyncio.sleep(0.005)


@pytest.fixture
async def host(tmp_path: Path) -> Host:
    return Host(tmp_path)


async def test_a_device_code_sign_in_becomes_the_kinds_login(host: Host) -> None:
    flow, terminal = await host.begin(HarnessKind.CODEX)
    assert terminal.size == (_QUICK.columns, _QUICK.rows)
    terminal.reader = lambda text: {"interaction": _DEVICE_CODE} if "ABCD-12345" in text else None
    # A hyperlink and colours, as a CLI draws them.
    terminal.say(b"Open \x1b]8;;https://auth.example.test/device\x07the link\x1b]8;;\x07\r\n")
    terminal.say(b"   \x1b[94mABCD-12345\x1b[0m\r\n")

    waiting = await host.reaches(flow, "waiting")

    assert waiting.interaction == DeviceCodeInteraction(
        url="https://auth.example.test/device", code="ABCD-12345"
    )
    assert terminal.prompts[-1] == "Open the link\n   ABCD-12345\n"
    assert not host.managed(HarnessKind.CODEX).exists()
    # Browser and device-code steps take no answer.
    with pytest.raises(DomainError) as refused:
        await host.flows.answer(flow.kind, flow.id, LoginAnswer(input="x"))
    assert refused.value.code is ErrorCode.INVALID_STATE

    # The CLI notices the approval and writes its login; it need not exit.
    terminal.file = _CODEX_LOGIN
    done = await host.reaches(flow, "succeeded")

    assert (done.interaction, done.failure, done.message) == (None, None, None)
    kept = host.managed(HarnessKind.CODEX)
    assert kept.read_bytes() == _CODEX_LOGIN
    assert stat.S_IMODE(kept.stat().st_mode) == 0o600
    assert stat.S_IMODE(kept.parent.stat().st_mode) == 0o700
    await until(terminal.closed.is_set)
    # A sandbox of the kind now finds it, and the status names it.
    assert host.config.auth_file(HarnessKind.CODEX, host.environ) == str(kept)
    status = credential_statuses(host.config, host.environ)[list(HarnessKind).index(flow.kind)]
    assert (status.state, status.source) == ("authenticated", "managed_login")
    assert (status.can_sign_in, status.has_managed_login) == (True, True)


async def test_a_pasted_code_is_typed_into_the_cli(host: Host) -> None:
    flow, terminal = await host.begin(HarnessKind.CLAUDE)
    terminal.reader = lambda text: {"interaction": _PASTE_CODE} if "Paste" in text else None
    terminal.say(b"visit: https://auth.example.test/authorize?state=x\r\nPaste code here > ")
    waiting = await host.reaches(flow, "waiting")
    assert waiting.interaction == CredentialsInteraction(
        url="https://auth.example.test/authorize?state=x",
        fields=(LoginField(name="code", label="Authentication code", secret=True),),
    )

    for wrong in (
        LoginAnswer(input="abc"),
        LoginAnswer(fields={"other": "abc"}),
        LoginAnswer(fields={"code": "two\nlines"}),
        LoginAnswer(fields={"code": ""}),
    ):
        with pytest.raises(DomainError) as refused:
            await host.flows.answer(flow.kind, flow.id, wrong)
        assert refused.value.code is ErrorCode.INVALID_STATE
    assert terminal.written == []

    answered = await host.flows.answer(flow.kind, flow.id, LoginAnswer(fields={"code": "c0de#x"}))

    assert (answered.state, answered.interaction) == ("verifying", None)
    assert terminal.written == [b"c0de#x\r"]
    # What was answered is not read again: the old prompt asks for nothing new.
    terminal.say(b"\r\nLogin successful.\r\n")
    await until(lambda: terminal.prompts[-1] == "\nLogin successful.\n")
    assert host.get(flow).state == "verifying"

    # The file is there but holds no Claude login, and the CLI ends.
    terminal.file = json.dumps({"mcpOAuth": {}}).encode()
    terminal.end(0)
    failed = await host.reaches(flow, "failed")
    assert (failed.failure, failed.message) == ("no_login", "The sign-in ended without a login.")
    assert not host.managed(HarnessKind.CLAUDE).exists()


async def test_the_terminal_is_offered_when_nothing_is_read_out_of_the_output(
    tmp_path: Path,
) -> None:
    host = Host(tmp_path, LoginPolicy(quiet=0.01, read_latest=0.05, terminal_after=0.15))
    flow, terminal = await host.begin(HarnessKind.GROK)
    # A reading that is no interaction counts as none.
    terminal.reader = lambda text: {"interaction": {"type": "browser", "url": "ftp://x"}}
    terminal.say(b"something unexpected\r\n")

    waiting = await host.reaches(flow, "waiting")

    assert waiting.interaction == TerminalInteraction(columns=120, rows=40)
    assert terminal.prompts == ["something unexpected\n"]
    with pytest.raises(DomainError):
        await host.flows.answer(flow.kind, flow.id, LoginAnswer(fields={"code": "x"}))
    resized = await host.flows.answer(
        flow.kind, flow.id, LoginAnswer(input="y\r", columns=100, rows=30)
    )
    assert resized.interaction == TerminalInteraction(columns=100, rows=30)
    assert (terminal.written, terminal.size) == ([b"y\r"], (100, 30))
    # The output is no longer read once the terminal is shown.
    terminal.say(b"more\r\n")
    await asyncio.sleep(0.1)
    assert len(terminal.prompts) == 1
    await host.flows.cancel(flow.kind, flow.id)


async def test_a_terminal_can_be_asked_for_from_the_start(host: Host) -> None:
    flow, terminal = await host.begin(
        HarnessKind.OPENCODE, StartLogin(terminal=True, columns=90, rows=28)
    )

    waiting = await host.reaches(flow, "waiting")

    assert terminal.size == (90, 28)
    assert waiting.interaction == TerminalInteraction(columns=90, rows=28)
    terminal.say(b"Select provider\r\n")
    await asyncio.sleep(0.1)
    assert terminal.prompts == []
    await host.flows.cancel(flow.kind, flow.id)


async def test_the_image_can_ask_for_the_terminal_and_type_for_the_user(host: Host) -> None:
    flow, terminal = await host.begin(HarnessKind.PRIME_AGENT)
    terminal.reader = lambda text: {"terminal": True, "input": "/login\r", "interaction": None}
    terminal.say(b"\x1b[2J\x1b[HPrime Agent")

    waiting = await host.reaches(flow, "waiting")

    assert isinstance(waiting.interaction, TerminalInteraction)
    assert terminal.written == [b"/login\r"]
    await host.flows.cancel(flow.kind, flow.id)


async def test_keystrokes_the_image_asks_for_are_typed_once(host: Host) -> None:
    flow, terminal = await host.begin(HarnessKind.MUSE)
    terminal.reader = lambda text: {"interaction": _DEVICE_CODE, "input": "\r"}
    terminal.say(b"Press Enter to open it in your browser:")
    await host.reaches(flow, "waiting")
    terminal.say(b"\r\nWaiting for approval\r\n")
    await until(lambda: len(terminal.prompts) == 2)

    assert terminal.written == [b"\r"]
    assert isinstance(host.get(flow).interaction, DeviceCodeInteraction)
    await host.flows.cancel(flow.kind, flow.id)


async def test_a_cli_that_ends_without_a_usable_login_fails_the_flow(host: Host) -> None:
    flow, terminal = await host.begin(HarnessKind.CODEX)
    terminal.say(b"/opt/tth/venv/bin/python: No module named tth_codex.login\r\n")
    terminal.end(1)
    outdated = await host.reaches(flow, "failed")
    assert outdated.failure == "unsupported_image"
    assert outdated.message is not None and "deploy/build-splits.sh" in outdated.message
    await until(terminal.closed.is_set)

    # A login the gateway cannot read is not kept, and is never called missing.
    flow, terminal = await host.begin(HarnessKind.GROK)
    terminal.file = b"not json"
    terminal.end(0)
    unusable = await host.reaches(flow, "failed")
    assert unusable.failure == "unsupported_login"
    assert not host.managed(HarnessKind.GROK).exists()

    flow, terminal = await host.begin(HarnessKind.CURSOR)
    terminal.end(130)
    assert (await host.reaches(flow, "failed")).failure == "no_login"


async def test_a_half_written_login_is_looked_at_again(host: Host) -> None:
    flow, terminal = await host.begin(HarnessKind.CODEX)
    terminal.file = _CODEX_LOGIN[:20]
    await asyncio.sleep(0.1)
    assert host.get(flow).state == "starting"

    terminal.file = _CODEX_LOGIN

    await host.reaches(flow, "succeeded")


async def test_a_sign_in_that_cannot_start_says_why(host: Host) -> None:
    host.terminals.failure = DomainError(
        ErrorCode.SANDBOX_UNAVAILABLE,
        "docker daemon is unreachable: secret detail",
        details={"kind": "codex", "reason": "docker_unavailable"},
    )

    flow = await host.flows.begin(HarnessKind.CODEX, StartLogin())
    failed = await host.reaches(flow, "failed")

    assert failed.failure == "start_failed"
    assert failed.message == "Docker is not reachable on the TalkToHarnesses host"

    host.terminals.failure = RuntimeError("unexpected")
    flow = await host.flows.begin(HarnessKind.CODEX, StartLogin())
    crashed = await host.reaches(flow, "failed")
    assert (crashed.failure, crashed.message) == (
        "start_failed",
        "The sign-in could not be started.",
    )


async def test_a_sign_in_nobody_finishes_expires(tmp_path: Path) -> None:
    host = Host(tmp_path, LoginPolicy(lifetime=0.15, file_interval=0.02))
    flow, terminal = await host.begin(HarnessKind.CODEX)
    assert flow.expires_at > flow.started_at

    expired = await host.reaches(flow, "failed")

    assert expired.failure == "expired"
    await until(terminal.closed.is_set)


async def test_cancelling_ends_the_cli_and_keeps_nothing(host: Host) -> None:
    flow, terminal = await host.begin(HarnessKind.CODEX)

    cancelled = await host.flows.cancel(flow.kind, flow.id)

    assert (cancelled.state, cancelled.failure) == ("cancelled", None)
    assert terminal.closed.is_set()
    # A login the CLI wrote on its way out is not adopted.
    terminal.file = _CODEX_LOGIN
    await asyncio.sleep(0.1)
    assert not host.managed(HarnessKind.CODEX).exists()
    assert (await host.flows.cancel(flow.kind, flow.id)).state == "cancelled"
    with pytest.raises(DomainError):
        await host.flows.answer(flow.kind, flow.id, LoginAnswer(input="x"))


async def test_one_sign_in_runs_per_kind(host: Host) -> None:
    first, terminal = await host.begin(HarnessKind.CODEX)

    with pytest.raises(DomainError) as busy:
        await host.flows.begin(HarnessKind.CODEX, StartLogin())
    assert busy.value.code is ErrorCode.LOGIN_IN_PROGRESS
    other, _ = await host.begin(HarnessKind.GROK)

    await host.flows.cancel(first.kind, first.id)
    second, _ = await host.begin(HarnessKind.CODEX)
    assert [flow.id for flow in host.flows.list(HarnessKind.CODEX)] == [second.id, first.id]
    assert [flow.id for flow in host.flows.list(HarnessKind.GROK)] == [other.id]
    assert host.flows.list(HarnessKind.MUSE) == ()
    # A flow is found under its own kind only.
    for kind, login_id in ((HarnessKind.GROK, first.id), (HarnessKind.CODEX, uuid4())):
        with pytest.raises(DomainError) as missing:
            host.flows.get(kind, login_id)
        assert missing.value.code is ErrorCode.NOT_FOUND
    await host.flows.shutdown()


async def test_finished_flows_are_forgotten_after_a_while(tmp_path: Path) -> None:
    host = Host(tmp_path, LoginPolicy(keep_finished=0.05, file_interval=0.02))
    first, _ = await host.begin(HarnessKind.CODEX)
    await host.flows.cancel(first.kind, first.id)
    await asyncio.sleep(0.1)

    # Reads enforce keep_finished even when no new flow is started.
    assert host.flows.list(HarnessKind.CODEX) == ()
    with pytest.raises(DomainError) as missing:
        host.flows.get(first.kind, first.id)
    assert missing.value.code is ErrorCode.NOT_FOUND
    with pytest.raises(DomainError) as missing_output:
        host.flows.output(first.kind, first.id)
    assert missing_output.value.code is ErrorCode.NOT_FOUND

    second, _ = await host.begin(HarnessKind.CODEX)

    assert [flow.id for flow in host.flows.list(HarnessKind.CODEX)] == [second.id]
    await host.flows.shutdown()


async def test_a_sign_in_is_refused_where_it_would_not_become_the_login(tmp_path: Path) -> None:
    configured = Host(tmp_path, TTH_SANDBOX_CODEX_AUTH_FILE=str(tmp_path / "codex.json"))
    with pytest.raises(DomainError) as refused:
        await configured.flows.begin(HarnessKind.CODEX, StartLogin())
    assert refused.value.code is ErrorCode.INVALID_STATE
    status = credential_statuses(configured.config, configured.environ)
    assert not status[list(HarnessKind).index(HarnessKind.CODEX)].can_sign_in
    assert status[list(HarnessKind).index(HarnessKind.GROK)].can_sign_in

    api_environ = {"HOME": str(tmp_path / "home"), "OPENAI_API_KEY": "sk-test"}
    api_config = SandboxConfig.from_env({**api_environ, "TTH_LOGIN_DIR": str(tmp_path / "logins")})
    with_api_key = LoginFlows(api_config, ScriptedTerminals(), environ=api_environ)
    with pytest.raises(DomainError) as shadowed:
        await with_api_key.begin(HarnessKind.CODEX, StartLogin())
    assert shadowed.value.code is ErrorCode.INVALID_STATE
    api_status = credential_statuses(api_config, api_environ)
    assert not api_status[list(HarnessKind).index(HarnessKind.CODEX)].can_sign_in

    nowhere = LoginFlows(SandboxConfig(), ScriptedTerminals(), environ={})
    with pytest.raises(DomainError):
        await nowhere.begin(HarnessKind.CODEX, StartLogin())
    assert await nowhere.sign_out(HarnessKind.CODEX) is False


async def test_output_is_read_in_pages_and_old_output_is_dropped(tmp_path: Path) -> None:
    host = Host(tmp_path, LoginPolicy(output_limit=10, output_page=4, file_interval=0.02))
    flow, terminal = await host.begin(HarnessKind.CODEX, StartLogin(terminal=True))
    terminal.say(b"0123456789")
    await until(lambda: host.get(flow).output_end == 10)

    def page(after: int) -> tuple[int, int, bytes]:
        output = host.flows.output(flow.kind, flow.id, after)
        return output.offset, output.end, base64.b64decode(output.data)

    assert page(0) == (0, 4, b"0123")
    assert page(4) == (4, 8, b"4567")
    assert page(8) == (8, 10, b"89")
    assert page(10) == (10, 10, b"")
    assert page(99) == (10, 10, b"")

    terminal.say(b"abcde")
    await until(lambda: host.get(flow).output_end == 15)
    # Only the last ten bytes are kept; a reader that fell behind skips ahead.
    assert page(0) == (5, 9, b"5678")
    await host.flows.cancel(flow.kind, flow.id)


async def test_events_follow_a_flow_to_its_end(host: Host) -> None:
    flow, terminal = await host.begin(HarnessKind.CODEX)
    terminal.reader = lambda text: {"interaction": _DEVICE_CODE}
    seen: list[LoginFlow | LoginOutput | None] = []

    async def follow() -> None:
        async for item in host.flows.events(flow.kind, flow.id, keepalive=0.05):
            seen.append(item)

    follower = asyncio.create_task(follow())
    await until(lambda: len(seen) > 0)
    terminal.say(b"code ABCD-12345\r\n")
    await host.reaches(flow, "waiting")
    await until(lambda: None in seen)
    terminal.file = _CODEX_LOGIN
    await asyncio.wait_for(follower, 3)

    states = [item.state for item in seen if isinstance(item, LoginFlow)]
    assert states == ["starting", "waiting", "succeeded"]
    output = b"".join(base64.b64decode(item.data) for item in seen if isinstance(item, LoginOutput))
    assert output == b"code ABCD-12345\r\n"
    # A finished flow replays its end and output from where the reader asks.
    replay = [item async for item in host.flows.events(flow.kind, flow.id, after=5)]
    assert [type(item) for item in replay] == [LoginFlow, LoginOutput]
    assert isinstance(replay[1], LoginOutput) and replay[1].offset == 5


async def test_signing_out_removes_only_the_managed_login(host: Host) -> None:
    home_login = Path(host.environ["HOME"]) / ".codex" / "auth.json"
    home_login.parent.mkdir(parents=True)
    home_login.write_bytes(_CODEX_LOGIN)
    assert await host.flows.sign_out(HarnessKind.CODEX) is False
    assert host.terminals.logouts == []

    flow, terminal = await host.begin(HarnessKind.CODEX)
    terminal.file = _CODEX_LOGIN
    await host.reaches(flow, "succeeded")
    assert host.config.auth_file(HarnessKind.CODEX, host.environ) != str(home_login)

    assert await host.flows.sign_out(HarnessKind.CODEX) is True

    assert host.terminals.logouts == [(HarnessKind.CODEX, _CODEX_LOGIN)]
    assert not host.managed(HarnessKind.CODEX).parent.exists()
    # The login made on the host itself is the kind's login again.
    assert home_login.read_bytes() == _CODEX_LOGIN
    assert host.config.auth_file(HarnessKind.CODEX, host.environ) == str(home_login)


async def test_a_logout_command_that_fails_still_signs_out(host: Host) -> None:
    flow, terminal = await host.begin(HarnessKind.CODEX)
    terminal.file = _CODEX_LOGIN
    await host.reaches(flow, "succeeded")
    host.terminals.logout_failure = DomainError(ErrorCode.SANDBOX_UNAVAILABLE, "no docker")

    assert await host.flows.sign_out(HarnessKind.CODEX) is True

    assert not host.managed(HarnessKind.CODEX).exists()


async def test_sign_out_takes_the_login_before_running_logout(host: Host) -> None:
    flow, terminal = await host.begin(HarnessKind.CODEX)
    terminal.file = _CODEX_LOGIN
    await host.reaches(flow, "succeeded")

    logout_entered = threading.Event()
    release_logout = threading.Event()
    original_logout = host.terminals.logout

    def slow_logout(kind: HarnessKind, login: bytes) -> bool:
        logout_entered.set()
        release_logout.wait(timeout=3)
        return original_logout(kind, login)

    host.terminals.logout = slow_logout  # type: ignore[method-assign]
    signing_out = asyncio.create_task(host.flows.sign_out(HarnessKind.CODEX))
    await asyncio.to_thread(logout_entered.wait, 3)

    # The old managed login is already gone, so a concurrent sign-out is a no-op
    # and a replacement sign-in survives the slow logout finishing.
    assert not host.managed(HarnessKind.CODEX).exists()
    assert await host.flows.sign_out(HarnessKind.CODEX) is False

    newer = _CODEX_LOGIN.replace(b"acct", b"newer")
    replacement, next_terminal = await host.begin(HarnessKind.CODEX)
    next_terminal.file = newer
    await host.reaches(replacement, "succeeded")

    release_logout.set()
    assert await signing_out is True
    assert host.managed(HarnessKind.CODEX).read_bytes() == newer
    assert host.terminals.logouts == [(HarnessKind.CODEX, _CODEX_LOGIN)]


async def test_no_sign_in_outlives_the_proxy(host: Host) -> None:
    host.terminals.leftovers = 2
    await host.flows.start()
    host.terminals.leftovers = RuntimeError("no docker")
    await host.flows.start()

    flow, terminal = await host.begin(HarnessKind.CODEX)
    opening = await host.flows.begin(HarnessKind.GROK, StartLogin())

    await host.flows.shutdown()

    stopped = host.get(flow)
    assert (stopped.state, stopped.failure) == ("failed", "interrupted")
    assert terminal.closed.is_set()
    assert host.get(opening).state == "failed"
    await until(lambda: all(opened.closed.is_set() for opened in host.terminals.opened))


def test_plain_text_is_what_a_person_reads() -> None:
    drawn = (
        b"\x1b[36mTip\x1b[0m\r\n"
        b"visit: \x1b]8;;https://a.test/x\x07\x1b[94mhttps://a.test/x\x1b[39m\x1b]8;;\x07\r\n"
        b"\x1b]0;title\x1b\\\x1b(Bone\rtwo\x07 \xe2\x80\xa6 \xff"
    )

    assert plain_text(drawn) == "Tip\nvisit: https://a.test/x\none\ntwo … �"


async def test_prompt_reading_does_not_resurrect_finished_flow_or_clobber_verifying(
    host: Host,
) -> None:
    flow, terminal = await host.begin(HarnessKind.CODEX)
    in_parse = threading.Event()
    release_parse = threading.Event()
    calls = 0

    def slow_reader(text: str) -> Mapping[str, object] | None:
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"interaction": _PASTE_CODE}
        in_parse.set()
        release_parse.wait(timeout=3)
        return {"interaction": _PASTE_CODE}

    terminal.reader = slow_reader
    terminal.say(b"Paste code here\r\n")
    await host.reaches(flow, "waiting")

    # Trigger a second parse that is still in flight when the user answers.
    terminal.say(b"still waiting\r\n")
    await asyncio.to_thread(in_parse.wait, 3)

    answered = await host.flows.answer(
        flow.kind, flow.id, LoginAnswer(fields={"code": "secret-code"})
    )
    assert answered.state == "verifying"

    # Let the stale parse finish; it must not flip verifying back to waiting.
    release_parse.set()
    await asyncio.sleep(0.05)
    assert host.get(flow).state == "verifying"

    # A finished/failed flow cannot be resurrected by a late _apply() after _type().
    internal = host.flows._flow(flow.kind, flow.id)
    write_entered = threading.Event()
    release_write = threading.Event()
    original_write = terminal.write

    def slow_write(data: bytes) -> None:
        write_entered.set()
        release_write.wait(timeout=3)
        original_write(data)

    terminal.write = slow_write  # type: ignore[method-assign]
    apply_task = asyncio.create_task(
        host.flows._apply(
            internal,
            terminal,
            {"input": "\r", "interaction": _DEVICE_CODE},
            expected_read_from=internal.read_from,
        )
    )
    await asyncio.to_thread(write_entered.wait, 3)
    host.flows._fail(internal, "expired")
    release_write.set()
    await apply_task

    snapshot = host.get(flow)
    assert (snapshot.state, snapshot.failure, snapshot.interaction) == ("failed", "expired", None)
    await host.flows.shutdown()


async def test_verifying_falls_back_to_terminal_when_cli_prints_nothing(tmp_path: Path) -> None:
    host = Host(tmp_path, LoginPolicy(quiet=0.01, read_latest=0.05, terminal_after=0.12))
    flow, terminal = await host.begin(HarnessKind.CLAUDE)
    terminal.reader = lambda text: {"interaction": _PASTE_CODE} if "Paste" in text else None
    terminal.say(b"Paste code here > ")
    await host.reaches(flow, "waiting")

    # Answering enters verifying; even if the CLI emits no output afterward,
    # _read_prompts wakes and falls back to the terminal once terminal_after elapses.
    answered = await host.flows.answer(flow.kind, flow.id, LoginAnswer(fields={"code": "c0de#x"}))
    assert answered.state == "verifying"

    fallback = await host.reaches(flow, "waiting")
    assert fallback.interaction == TerminalInteraction(columns=120, rows=40)
    await host.flows.shutdown()


async def test_prompt_reader_error_still_falls_back_to_terminal(tmp_path: Path) -> None:
    host = Host(tmp_path, LoginPolicy(quiet=0.01, read_latest=0.05, terminal_after=0.12))
    flow, terminal = await host.begin(HarnessKind.CODEX)

    def broken_reader(text: str) -> Mapping[str, object] | None:
        raise OSError("transient docker socket error")

    terminal.reader = broken_reader
    terminal.say(b"Sign in prompt\r\n")

    fallback = await host.reaches(flow, "waiting")
    assert fallback.interaction == TerminalInteraction(columns=120, rows=40)
    await host.flows.shutdown()


async def test_sign_out_serializes_with_adopt_without_unsupported_login(host: Host) -> None:
    # Seed an existing managed login, then overlap sign_out() with a flow adopting a new one.
    managed = host.config.managed_logins()
    assert managed is not None
    managed.adopt(HarnessKind.CODEX, _CODEX_LOGIN)

    flow, terminal = await host.begin(HarnessKind.CODEX)
    newer = _CODEX_LOGIN.replace(b"acct", b"newer")
    terminal.file = newer

    sign_out_task = asyncio.create_task(host.flows.sign_out(HarnessKind.CODEX))
    await host.reaches(flow, "succeeded")
    await sign_out_task

    assert host.get(flow).failure is None
    await host.flows.shutdown()


async def test_cancel_waits_for_in_flight_adopt_and_reports_succeeded(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    from talktoharnesses.remote.managed_logins import ManagedLogins

    adopt_entered = threading.Event()
    release_adopt = threading.Event()
    original_adopt = ManagedLogins.adopt

    def slow_adopt(self: ManagedLogins, kind: HarnessKind, content: bytes) -> None:
        adopt_entered.set()
        release_adopt.wait(timeout=3)
        original_adopt(self, kind, content)

    monkeypatch.setattr(ManagedLogins, "adopt", slow_adopt)

    flow, terminal = await host.begin(HarnessKind.CODEX)
    terminal.file = _CODEX_LOGIN
    await asyncio.to_thread(adopt_entered.wait, 3)

    cancel_task = asyncio.create_task(host.flows.cancel(flow.kind, flow.id))
    await asyncio.sleep(0.05)
    assert not cancel_task.done()

    release_adopt.set()
    result = await cancel_task

    assert result.state == "succeeded"
    managed = host.config.managed_logins()
    assert managed is not None and managed.exists(HarnessKind.CODEX)
    await host.flows.shutdown()


async def test_resize_terminal_is_ignored_outside_terminal_waiting_phase(host: Host) -> None:
    from tth_types.logins import CredentialsInteraction, DeviceCodeInteraction, LoginField

    from talktoharnesses.remote.login_flows import _PromptReading, _WaitingPhase

    flow, terminal = await host.begin(HarnessKind.CODEX)
    internal = host.flows._flows[flow.id]
    # While still starting (not waiting for terminal input), resize_terminal is a no-op.
    assert internal.snapshot().state == "starting"
    columns_before, rows_before = internal.columns, internal.rows
    assert internal.resize_terminal(100, 40) is False
    assert (internal.columns, internal.rows) == (columns_before, rows_before)

    # Non-terminal waiting phases must not be overwritten by resize_terminal.
    creds_phase = _WaitingPhase(
        CredentialsInteraction(
            fields=(LoginField(name="api_key", label="API key", secret=True),),
        )
    )
    internal.phase = creds_phase
    assert internal.resize_terminal(100, 40) is False
    assert internal.phase == creds_phase

    device_phase = _WaitingPhase(
        DeviceCodeInteraction(url="https://example.test/device", code="ABCD-1234")
    )
    internal.phase = device_phase
    assert internal.resize_terminal(100, 40) is False
    assert internal.phase == device_phase

    # Stale prompt readings return before _PromptReading.parse runs.
    called = False
    original_parse = _PromptReading.parse

    def fail_if_called(
        cls: type[_PromptReading], raw: dict[str, object], *, kind: HarnessKind
    ) -> _PromptReading:
        nonlocal called
        called = True
        return original_parse(raw, kind=kind)

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(_PromptReading, "parse", classmethod(fail_if_called))
    try:
        await host.flows._apply(
            internal,
            terminal,
            {"interaction": _DEVICE_CODE},
            expected_read_from=internal.read_from + 1,
        )
        assert called is False
    finally:
        monkeypatch.undo()

    await host.flows.cancel(flow.kind, flow.id)
    assert terminal.closed.is_set()


async def test_sign_in_task_runs_in_a_detached_context(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    request_marker: contextvars.ContextVar[str | None] = contextvars.ContextVar(
        "request_marker", default=None
    )
    observed: list[str | None] = []
    original_open = host.terminals.open

    def open_and_record(kind: HarnessKind, *, columns: int, rows: int) -> ScriptedTerminal:
        observed.append(request_marker.get())
        return original_open(kind, columns=columns, rows=rows)

    monkeypatch.setattr(host.terminals, "open", open_and_record)
    token = request_marker.set("request-scope")
    try:
        flow, terminal = await host.begin(HarnessKind.CODEX)
    finally:
        request_marker.reset(token)

    try:
        assert observed == [None]
    finally:
        await host.flows.cancel(flow.kind, flow.id)
    assert terminal.closed.is_set()
