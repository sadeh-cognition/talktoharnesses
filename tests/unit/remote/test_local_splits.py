"""Splits as plain local processes: started, reused, replaced and stopped for real.

A stand-in ``tth_claude`` package serves instead of the real split, so these
tests need no installation and run on every platform the mode supports.
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from tth_types.adapter import HarnessSession, ResumeSessionRequest, StartSessionRequest
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.harness import HarnessConfiguration, LaunchSnapshot
from tth_types.providers import HarnessProviderConfigUpdate
from tth_types.sandbox import SandboxPolicyRef

from talktoharnesses.domain.models import SplitStreamCursor
from talktoharnesses.remote import local_environment as environment_mod
from talktoharnesses.remote import local_splits as local_mod
from talktoharnesses.remote import local_venv as venv_mod
from talktoharnesses.remote.adapter import RemoteHarnessAdapter
from talktoharnesses.remote.host_info import harness_host_infos, kinds_on_platform
from talktoharnesses.remote.local_environment import find_bash, local_environment
from talktoharnesses.remote.local_splits import (
    LOCAL_PROGRAMS,
    LocalSplits,
    missing_program,
    sandbox_backend,
)
from talktoharnesses.remote.provider_configs import save_provider_config
from talktoharnesses.remote.registry import build_remote_adapter_registry, running_adapter
from talktoharnesses.remote.sandbox import SandboxConfig
from talktoharnesses.remote.sandbox_workspace import WorkspaceSetupFailed

CLAUDE = HarnessKind.CLAUDE

# Answers health with what the environment and the test's files tell it, and
# keeps a child process, as a harness CLI would be.
_APP = """
import json, os, subprocess, sys
from pathlib import Path

STATE = Path(os.environ["FAKE_STATE"])
if (STATE / "crash").exists():
    print("the fake split cannot start")
    sys.exit(3)
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
(STATE / "child").write_text(str(child.pid))
(STATE / "environment").write_text(json.dumps(dict(os.environ)))


async def application(scope, receive, send):
    if scope["type"] == "lifespan":
        while True:
            message = await receive()
            await send({"type": message["type"] + ".complete"})
            if message["type"] == "lifespan.shutdown":
                (STATE / "stopped").write_text("gracefully")
                return
    sessions = STATE / "sessions"
    body = json.dumps({
        "kind": "claude",
        "sessions": int(sessions.read_text()) if sessions.exists() else 0,
    }).encode()
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": body})
"""


def _configuration(directory: Path) -> HarnessConfiguration:
    return HarnessConfiguration(kind=CLAUDE, working_directory=str(directory))


def _alive(pid: int) -> bool:
    if sys.platform == "win32":
        listed = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True, check=False
        )
        return str(pid) in listed.stdout
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # An orphan nobody has reaped yet is dead all the same.
    stat = Path(f"/proc/{pid}/stat")
    return not stat.exists() or stat.read_text().rsplit(")", 1)[1].split()[0] != "Z"


def _gone(pid: int) -> bool:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.1)
    return False


@pytest.fixture
def state(tmp_path: Path) -> Path:
    path = tmp_path / "fake-state"
    path.mkdir()
    return path


@pytest.fixture
def environ(tmp_path: Path, state: Path) -> dict[str, str]:
    package = tmp_path / "packages" / "tth_claude"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "asgi.py").write_text(_APP)
    return {
        **os.environ,
        "PYTHONPATH": str(package.parent),
        "FAKE_STATE": str(state),
        "TTH_LOGIN_DIR": str(tmp_path / "logins"),
        "TTH_LOCAL_ENV": "PYTHONPATH, FAKE_STATE",
        "TTH_JWT_SIGNING_KEY": "proxy-secret",
        "SOME_DATABASE_URL": "postgres://user:secret@db/app",
        "ANTHROPIC_API_KEY": "sk-claude",
        "OPENAI_API_KEY": "sk-codex",
    }


@pytest_asyncio.fixture
async def splits(
    tmp_path: Path, environ: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[LocalSplits]:
    def installed(_self: LocalSplits, _kind: HarnessKind) -> None:
        return None

    def python(_self: LocalSplits, _kind: HarnessKind) -> Path:
        return Path(sys.executable)

    monkeypatch.setattr(LocalSplits, "_install", installed)
    monkeypatch.setattr(LocalSplits, "_python", python)
    local = LocalSplits(
        SandboxConfig.from_env(environ), environ=environ, state_dir=tmp_path / "local"
    )
    yield local
    await local.shutdown()


@pytest.mark.asyncio
async def test_concurrent_first_uses_share_one_process(splits: LocalSplits) -> None:
    first, second = await asyncio.gather(splits.endpoint(CLAUDE), splits.endpoint(CLAUDE))

    assert first == second == await splits.endpoint(CLAUDE)
    assert first.base_url.startswith("http://127.0.0.1:")
    assert first.token
    assert first.loopback_alias is None
    async with httpx.AsyncClient(trust_env=False) as client:
        assert (await client.get(f"{first.base_url}/v1/health")).status_code == 200


@pytest.mark.asyncio
async def test_a_split_inherits_the_session_but_no_secret_of_the_proxy(
    splits: LocalSplits, state: Path
) -> None:
    endpoint = await splits.endpoint(CLAUDE)

    seen: dict[str, str] = json.loads((state / "environment").read_text())
    assert seen["TTH_SPLIT_TOKEN"] == endpoint.token
    # Its own provider key, not another kind's.
    assert seen["ANTHROPIC_API_KEY"] == "sk-claude"
    assert "PATH" in {name.upper() for name in seen}
    for secret in ("TTH_JWT_SIGNING_KEY", "SOME_DATABASE_URL", "OPENAI_API_KEY"):
        assert secret not in seen


@pytest.mark.asyncio
async def test_a_killed_split_starts_again_at_the_same_endpoint(
    splits: LocalSplits, state: Path
) -> None:
    before = await splits.endpoint(CLAUDE)
    child = int((state / "child").read_text())
    process = splits._splits[CLAUDE].process
    assert process is not None
    process.kill()
    process.wait()
    if sys.platform == "win32":
        assert await asyncio.to_thread(_gone, child)
    assert await splits.running_endpoint(_configuration(state)) is None

    # Adapters keep the endpoint they resolved, so it must not move.
    assert await splits.endpoint(CLAUDE) == before


@pytest.mark.asyncio
async def test_shutdown_is_graceful_and_leaves_no_process(splits: LocalSplits, state: Path) -> None:
    await splits.endpoint(CLAUDE)
    process = splits._splits[CLAUDE].process
    assert process is not None

    await splits.shutdown()

    assert (state / "stopped").read_text() == "gracefully"
    assert process.poll() is not None
    if sys.platform == "win32":
        assert await asyncio.to_thread(_gone, int((state / "child").read_text()))
    with pytest.raises(DomainError) as refused:
        await splits.endpoint(CLAUDE)
    assert refused.value.details["reason"] == "shutting_down"


def test_a_split_ends_with_a_proxy_that_was_killed(
    environ: dict[str, str], tmp_path: Path, state: Path
) -> None:
    script = f"""
import asyncio, os, sys
from pathlib import Path
from talktoharnesses.remote.local_splits import LocalSplits
from talktoharnesses.remote.sandbox import SandboxConfig
from tth_types.enums import HarnessKind

LocalSplits._install = lambda self, kind: None
LocalSplits._python = lambda self, kind: Path(sys.executable)
splits = LocalSplits(SandboxConfig.from_env(), state_dir=Path({str(tmp_path / "local")!r}))

async def main():
    await splits.endpoint(HarnessKind.CLAUDE)
    print(splits._splits[HarnessKind.CLAUDE].process.pid, flush=True)
    os._exit(9)

asyncio.run(main())
"""
    proxy = subprocess.run(
        [sys.executable, "-c", script],
        env=environ,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proxy.returncode == 9, proxy.stderr

    assert _gone(int(proxy.stdout))
    assert (state / "stopped").read_text() == "gracefully"


@pytest.mark.asyncio
async def test_a_split_that_cannot_start_reports_its_output(
    splits: LocalSplits, state: Path
) -> None:
    (state / "crash").touch()

    with pytest.raises(DomainError) as failed:
        await splits.endpoint(CLAUDE)

    assert failed.value.code is ErrorCode.SANDBOX_UNAVAILABLE
    assert failed.value.details["reason"] == "exited"
    assert "the fake split cannot start" in str(failed.value.details["output"])
    # The next use tries again.
    (state / "crash").unlink()
    assert (await splits.endpoint(CLAUDE)).token


@pytest.mark.asyncio
async def test_stop_spares_a_split_with_sessions(
    splits: LocalSplits, state: Path, tmp_path: Path
) -> None:
    configuration = _configuration(tmp_path)
    assert not await splits.stop(configuration)
    await splits.endpoint(CLAUDE)
    (state / "sessions").write_text("1")
    assert not await splits.stop(configuration)

    (state / "sessions").write_text("0")
    assert await splits.stop(configuration)
    assert await splits.running_endpoint(configuration) is None


@pytest.mark.asyncio
async def test_status_is_unsandboxed_and_reading_it_starts_nothing(
    splits: LocalSplits, tmp_path: Path
) -> None:
    configuration = _configuration(tmp_path)
    assert (await splits.status(configuration)).state == "unsandboxed"
    assert await running_adapter(splits, configuration) is None
    assert splits._splits == {}

    assert (await splits.prepare(configuration)).state == "unsandboxed"
    await splits.endpoint(CLAUDE)
    assert await running_adapter(splits, configuration) is not None


@pytest.mark.asyncio
async def test_missing_sources_and_uv_name_the_fix(
    tmp_path: Path, environ: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    sources = tmp_path / "sources"
    local = LocalSplits(
        SandboxConfig.from_env(environ),
        environ=environ,
        state_dir=tmp_path / "local",
        sources_dir=sources,
    )
    with pytest.raises(DomainError) as no_sources:
        await local.endpoint(CLAUDE)
    assert no_sources.value.details["reason"] == "sources_missing"
    assert "TTH_LOCAL_SPLITS_DIR" in no_sources.value.message

    (sources / "tth-claude").mkdir(parents=True)
    (sources / "tth-claude" / "pyproject.toml").touch()

    def nothing(_name: str, path: str | None = None) -> None:
        del path
        return None

    monkeypatch.setattr(venv_mod.shutil, "which", nothing)
    with pytest.raises(DomainError) as no_uv:
        await local.endpoint(CLAUDE)
    assert no_uv.value.details["reason"] == "uv_missing"


@pytest.mark.asyncio
async def test_credentials_are_the_clis_own_logins(
    splits: LocalSplits, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(local_mod.Path, "home", lambda: tmp_path)
    splits._environ = {"HOME": str(tmp_path), "TTH_SANDBOX_CLAUDE_AUTH_FILE": "/elsewhere"}
    login = tmp_path / ".claude" / ".credentials.json"
    login.parent.mkdir()
    login.write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "a", "refreshToken": "r", "expiresAt": 1}})
    )

    statuses = {status.kind: status for status in await splits.credentials()}

    assert statuses[CLAUDE].source == "host_login"
    assert not statuses[CLAUDE].can_sign_in
    assert statuses[HarnessKind.CODEX].state == "unauthenticated"


@pytest.mark.asyncio
async def test_only_the_built_in_harness_gets_the_provider_relay(
    splits: LocalSplits, environ: dict[str, str], tmp_path: Path
) -> None:
    environ["TTH_LOCAL_BASH"] = sys.executable  # any file that exists
    save_provider_config(
        splits.provider_config,
        "openai",
        HarnessProviderConfigUpdate(api_key="sk-provider"),
        {},
    )
    split = local_mod._Split()
    harness = await asyncio.to_thread(splits._environment, HarnessKind.HARNESS, split)
    claude = await asyncio.to_thread(splits._environment, CLAUDE, split)

    assert "TTH_PROVIDER_GATEWAY_URL" not in claude
    assert "sk-provider" not in harness.values()
    assert harness["TTH_LOCAL_BASH"] == sys.executable
    async with httpx.AsyncClient(trust_env=False) as client:
        listed = await client.get(harness["TTH_PROVIDER_GATEWAY_URL"] + "/_providers")
    assert "openai" in {provider["id"] for provider in listed.json()["providers"]}
    status = {item.kind: item for item in await splits.credentials()}[HarnessKind.HARNESS]
    assert (status.state, status.source) == ("authenticated", "managed_login")


def test_windows_keeps_providers_in_one_place_whatever_home_says(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(local_mod.sys, "platform", "win32")
    state = tmp_path / "local"
    assert local_mod._provider_dir({"HOME": "/c/Users/someone"}, state) == str(state / "logins")
    assert local_mod._provider_dir({}, state) == str(state / "logins")
    assert local_mod._provider_dir({"TTH_LOGIN_DIR": "D:/logins"}, state) == "D:/logins"


@pytest.mark.parametrize(
    ("value", "expected"), [("", "docker"), ("docker", "docker"), (" None ", "none")]
)
def test_backend_defaults_to_docker(value: str, expected: str) -> None:
    assert sandbox_backend({"TTH_SANDBOX_BACKEND": value}) == expected
    assert sandbox_backend({}) == "docker"


def test_an_unknown_backend_is_refused() -> None:
    with pytest.raises(ValueError, match="TTH_SANDBOX_BACKEND"):
        sandbox_backend({"TTH_SANDBOX_BACKEND": "off"})


def test_the_proxys_virtual_environment_leaves_the_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    own = tmp_path / "venv" / ("Scripts" if sys.platform == "win32" else "bin")
    monkeypatch.setattr(environment_mod.sys, "prefix", str(tmp_path / "venv"))
    path = os.pathsep.join((str(own), str(tmp_path)))

    assert local_environment({"PATH": path, "EMPTY": ""}, ("EMPTY",)) == {"PATH": str(tmp_path)}


# ----------------------------------------------------------------------
# Workspace setup
# ----------------------------------------------------------------------

needs_bash = pytest.mark.skipif(find_bash(os.environ) is None, reason="needs bash")


def _project(tmp_path: Path, script: str) -> Path:
    project = tmp_path / "project"
    (project / ".tth").mkdir(parents=True)
    (project / ".tth" / "setup.sh").write_text(script, newline="\n")
    return project


@needs_bash
@pytest.mark.asyncio
async def test_setup_runs_once_for_every_kind(splits: LocalSplits, tmp_path: Path) -> None:
    project = _project(
        tmp_path, 'echo "kind $TTH_HARNESS_KIND key ${TTH_JWT_SIGNING_KEY:-none}"\ntouch made\n'
    )
    started: list[str] = []

    outcome = await splits.prepare_workspace(
        CLAUDE, str(project), on_started=lambda event: started.append(event.setup_file)
    )

    assert outcome is not None and outcome.status == "succeeded"
    assert "kind claude key none" in outcome.output_tail
    assert started == [".tth/setup.sh"]
    assert (project / "made").exists()
    # Without sandboxes the kinds share one environment, so one setup does.
    again = await splits.prepare_workspace(HarnessKind.CODEX, str(project))
    assert again is not None and again.status == "skipped"


@needs_bash
@pytest.mark.asyncio
async def test_failed_and_endless_setups_are_reported(splits: LocalSplits, tmp_path: Path) -> None:
    project = _project(tmp_path, "echo broken\nexit 7\n")
    with pytest.raises(WorkspaceSetupFailed) as failed:
        await splits.prepare_workspace(CLAUDE, str(project))
    assert (failed.value.exit_code, failed.value.output_tail.strip()) == (7, "broken")

    (project / ".tth" / "setup.sh").write_text("sleep 60\n", newline="\n")
    splits._workspace_preparation.timeout = 1.5
    with pytest.raises(WorkspaceSetupFailed) as endless:
        await splits.prepare_workspace(CLAUDE, str(project))
    assert endless.value.reason == "timeout"


@pytest.mark.asyncio
async def test_setup_without_bash_names_the_fix(splits: LocalSplits, tmp_path: Path) -> None:
    project = _project(tmp_path, "true\n")
    splits._environ = {**splits._environ, "TTH_LOCAL_BASH": str(tmp_path / "no-bash")}
    with pytest.raises(WorkspaceSetupFailed, match="TTH_LOCAL_BASH"):
        await splits.prepare_workspace(CLAUDE, str(project))


@pytest.mark.asyncio
async def test_setup_can_be_switched_off(splits: LocalSplits, tmp_path: Path) -> None:
    splits.config = splits.config.model_copy(update={"workspace_setup_enabled": False})
    assert await splits.prepare_workspace(CLAUDE, str(_project(tmp_path, "exit 1\n"))) is None


def test_windows_never_picks_the_bash_on_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``bash.exe`` on a Windows ``PATH`` is WSL's; Git's sits beside git."""
    git = tmp_path / "Git" / "cmd" / "git.exe"
    bash = tmp_path / "Git" / "bin" / "bash.exe"
    for path in (git, bash):
        path.parent.mkdir(parents=True)
        path.touch()

    found: dict[str, str] = {
        "git": str(git),
        "bash": "C:/Windows/System32/bash.exe",
    }

    def which(name: str, path: str | None = None) -> str | None:
        del path
        return found.get(name)

    monkeypatch.setattr(environment_mod.sys, "platform", "win32")
    monkeypatch.setattr(environment_mod.shutil, "which", which)

    assert find_bash({}) == str(bash)


def test_an_agents_bash_on_windows_is_gits(
    splits: LocalSplits, environ: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    bash = Path(sys.executable)  # any file that exists
    environ["TTH_LOCAL_BASH"] = str(bash)
    split = local_mod._Split()
    environ["PATH"] = "C:/Windows/System32"
    monkeypatch.setattr(local_mod.sys, "platform", "win32")

    path = splits._environment(CLAUDE, split)["PATH"]

    assert path == os.pathsep.join([str(bash.parent), "C:/Windows/System32"])


@pytest.mark.asyncio
async def test_a_session_of_an_ended_split_is_gone_without_starting_another(
    splits: LocalSplits, tmp_path: Path
) -> None:
    adapter = RemoteHarnessAdapter(CLAUDE, splits)
    ids = {"conversation_id": uuid4(), "binding_id": uuid4()}
    with pytest.raises(DomainError) as gone:
        await adapter.reattach(
            HarnessSession(kind=CLAUDE, native_session_id="n", **ids),
            configuration=_configuration(tmp_path),
            cursor=SplitStreamCursor(session_id=uuid4(), binding_id=ids["binding_id"], frame_id=1),
        )
    assert gone.value.code is ErrorCode.NOT_FOUND
    assert splits._splits == {}


@pytest.mark.asyncio
async def test_the_registry_drives_every_kind_through_the_local_splits(
    splits: LocalSplits,
) -> None:
    registry = build_remote_adapter_registry(splits)
    assert registry.kinds() == frozenset(HarnessKind)
    adapter = registry.create(CLAUDE)
    assert isinstance(adapter, RemoteHarnessAdapter)
    client = await adapter.client_for_split()
    try:
        assert client.headers["X-TTH-Split-Token"] == (await splits.endpoint(CLAUDE)).token
    finally:
        await client.aclose()


def test_the_programs_are_the_ones_each_split_resolves() -> None:
    """A split's own table is the one it runs by; the host only reports it."""
    root = Path(__file__).resolve().parents[3]
    found: dict[str, tuple[str, str]] = {}
    for kind in HarnessKind:
        package = f"tth_{kind.value}"
        source = root / package.replace("_", "-") / "src" / package / "shared" / "paths.py"
        for node in ast.parse(source.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.AnnAssign) and isinstance(node.value, ast.Dict):
                for key, value in zip(node.value.keys, node.value.values, strict=True):
                    assert isinstance(key, ast.Attribute)
                    found[key.attr] = ast.literal_eval(value)
    assert found == {kind.name: program for kind, program in LOCAL_PROGRAMS.items()}


def test_a_missing_program_is_named(tmp_path: Path) -> None:
    environ = {"PATH": str(tmp_path)}
    assert missing_program(CLAUDE, environ) is None, "it brings its own"
    assert missing_program(HarnessKind.OPENCODE, environ) == "opencode"
    program = tmp_path / ("opencode.exe" if sys.platform == "win32" else "opencode")
    program.write_text("")
    program.chmod(0o755)
    assert missing_program(HarnessKind.OPENCODE, environ) is None
    elsewhere = {"TALKTOHARNESSES_OPENCODE_EXECUTABLE": str(tmp_path / "none")}
    assert missing_program(HarnessKind.OPENCODE, environ | elsewhere) == str(tmp_path / "none")


def test_a_login_runs_the_splits_own_module(
    environ: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installed: list[HarnessKind] = []

    def fake_install(kind: HarnessKind, **_: object) -> None:
        installed.append(kind)

    monkeypatch.setattr(venv_mod, "install_split", fake_install)

    command, environment = venv_mod.login_command(
        CLAUDE, environ=environ | {"SECRET": "x"}, state_dir=tmp_path
    )

    assert installed == [CLAUDE]
    assert command[1:] == ["-m", "tth_claude.login"]
    assert "SECRET" not in environment
    assert not hasattr(LocalSplits, "login_command")
    with pytest.raises(DomainError, match="model providers"):
        venv_mod.login_command(HarnessKind.HARNESS, environ=environ, state_dir=tmp_path)


# ----------------------------------------------------------------------
# Regression tests for policy refusal, concurrency, env isolation, and host_info
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_remote_adapter_refuses_sandbox_policy_on_local_splits(
    splits: LocalSplits, tmp_path: Path
) -> None:
    policy = SandboxPolicyRef(id=uuid4(), revision=1)
    config = HarnessConfiguration(
        kind=CLAUDE, working_directory=str(tmp_path), sandbox_policy=policy
    )
    adapter = RemoteHarnessAdapter(CLAUDE, splits)
    ids = {"conversation_id": uuid4(), "binding_id": uuid4()}
    from tth_types.harness import HarnessCapabilities

    launch = LaunchSnapshot(
        harness_version="1.0.0",
        working_directory=str(tmp_path),
        adapter_version="test",
        capabilities=HarnessCapabilities(kind=CLAUDE, version="1.0.0"),
    )

    with pytest.raises(DomainError) as exc_probe:
        await adapter.probe(config)
    assert exc_probe.value.code is ErrorCode.INVALID_STATE

    with pytest.raises(DomainError) as exc_start:
        await adapter.start(StartSessionRequest(configuration=config, launch=launch, **ids))
    assert exc_start.value.code is ErrorCode.INVALID_STATE

    with pytest.raises(DomainError) as exc_resume:
        await adapter.resume(
            ResumeSessionRequest(configuration=config, launch=launch, native_session_id="n", **ids)
        )
    assert exc_resume.value.code is ErrorCode.INVALID_STATE

    with pytest.raises(DomainError) as exc_ws:
        await adapter.prepare_workspace(config, working_directory=str(tmp_path))
    assert exc_ws.value.code is ErrorCode.INVALID_STATE

    with pytest.raises(DomainError) as exc_running:
        await running_adapter(splits, config)
    assert exc_running.value.code is ErrorCode.INVALID_STATE

    assert splits._splits == {}


@pytest.mark.asyncio
async def test_reattach_caches_running_endpoint_without_calling_endpoint_again(
    splits: LocalSplits, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolved = await splits.endpoint(CLAUDE)
    calls: list[HarnessKind] = []

    async def forbid_endpoint(kind: HarnessKind, required_paths: tuple[str, ...] = ()) -> object:
        del required_paths
        calls.append(kind)
        raise AssertionError("reattach must reuse running_endpoint instead of calling endpoint()")

    monkeypatch.setattr(splits, "endpoint", forbid_endpoint)

    from talktoharnesses.remote import adapter as adapter_mod

    opened: list[str] = []

    async def fake_open(
        adapter: RemoteHarnessAdapter,
        active: object,
        *,
        after: int,
        waits: object,
        sleep: object,
    ) -> list[object]:
        del active, after, waits, sleep
        client = await adapter.client_for_split()
        opened.append(str(client.base_url))
        return []

    monkeypatch.setattr(adapter_mod, "open_event_stream_patiently", fake_open)
    adapter = RemoteHarnessAdapter(CLAUDE, splits)
    ids = {"conversation_id": uuid4(), "binding_id": uuid4()}
    await adapter.reattach(
        HarnessSession(kind=CLAUDE, native_session_id="n", **ids),
        configuration=_configuration(tmp_path),
        cursor=SplitStreamCursor(session_id=uuid4(), binding_id=ids["binding_id"], frame_id=1),
    )
    assert calls == []
    assert opened == [resolved.base_url]


@pytest.mark.asyncio
async def test_shutdown_racing_with_sessions_check_and_launch_leaves_no_process(
    splits: LocalSplits, monkeypatch: pytest.MonkeyPatch
) -> None:
    await splits.endpoint(CLAUDE)
    entered = asyncio.Event()
    release = asyncio.Event()
    real_sessions = splits._sessions

    async def slow_sessions(kind: HarnessKind, split: local_mod._Split) -> int | None:
        entered.set()
        await release.wait()
        return await real_sessions(kind, split)

    monkeypatch.setattr(splits, "_sessions", slow_sessions)
    start_task = asyncio.create_task(splits._start(CLAUDE))
    await entered.wait()
    shutdown_task = asyncio.create_task(splits.shutdown())
    await asyncio.sleep(0.05)
    release.set()

    with pytest.raises(DomainError) as refused:
        await start_task
    assert refused.value.details["reason"] == "shutting_down"
    await shutdown_task
    assert splits._splits[CLAUDE].process is None


@pytest.mark.asyncio
async def test_concurrent_start_and_stop_are_serialized(
    splits: LocalSplits, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    await splits.endpoint(CLAUDE)
    configuration = _configuration(tmp_path)
    loop = asyncio.get_running_loop()
    end_entered = asyncio.Event()
    end_release = threading.Event()
    real_end = splits._end

    def slow_end(split: local_mod._Split) -> None:
        loop.call_soon_threadsafe(end_entered.set)
        end_release.wait(timeout=5.0)
        real_end(split)

    monkeypatch.setattr(splits, "_end", slow_end)
    stop_task = asyncio.create_task(splits.stop(configuration))
    await end_entered.wait()
    start_task = asyncio.create_task(splits.endpoint(CLAUDE))
    await asyncio.sleep(0.05)
    end_release.set()

    stopped = await stop_task
    restarted = await start_task
    assert stopped is True
    assert restarted.base_url.startswith("http://127.0.0.1:")
    assert splits._splits[CLAUDE].running


@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX process-group grandchild check")
@pytest.mark.asyncio
async def test_shutdown_terminates_active_install_process_tree(
    tmp_path: Path, environ: dict[str, str]
) -> None:
    pid_file = tmp_path / "grandchild.pid"
    fake_uv = tmp_path / "bin" / "uv"
    fake_uv.parent.mkdir(parents=True)
    fake_uv.write_text(
        "#!/bin/sh\n"
        f"{sys.executable} -c 'import time; time.sleep(60)' &\n"
        f"echo $! > {str(pid_file)!r}\n"
        "wait\n"
    )
    fake_uv.chmod(0o755)
    sources = tmp_path / "sources"
    (sources / "tth-claude").mkdir(parents=True)
    (sources / "tth-claude" / "pyproject.toml").touch()

    local = LocalSplits(
        SandboxConfig.from_env(environ),
        environ={**environ, "PATH": str(fake_uv.parent)},
        state_dir=tmp_path / "local",
        sources_dir=sources,
    )
    install_task = asyncio.create_task(asyncio.to_thread(local._install, CLAUDE))
    deadline = time.monotonic() + 5.0
    while not pid_file.exists() or not pid_file.read_text().strip():
        assert time.monotonic() < deadline
        await asyncio.sleep(0.02)
    grandchild_pid = int(pid_file.read_text().strip())

    await local.shutdown()
    with pytest.raises(DomainError):
        await install_task
    assert _gone(grandchild_pid)


@pytest.mark.asyncio
async def test_loopback_provider_relay_uses_injected_environ(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    injected = {"OPENAI_API_KEY": "sk-injected-only"}
    local = LocalSplits(SandboxConfig(), environ=injected, state_dir=tmp_path / "local")
    try:
        url = await asyncio.to_thread(local._provider_relay.ensure)
        async with httpx.AsyncClient(trust_env=False) as client:
            resp = await client.get(url + "/_providers")
        assert resp.status_code == 200
        assert "openai" in {provider["id"] for provider in resp.json()["providers"]}
    finally:
        await local.shutdown()


def test_windows_case_insensitive_env_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Stub shutil.which because patching sys.platform="win32" on POSIX causes
    # stdlib shutil.which to import Windows-only _winapi.
    seen_paths: list[str | None] = []

    def fake_which(cmd: str, path: str | None = None) -> str | None:
        seen_paths.append(path)
        if not path:
            return None
        for entry in path.split(os.pathsep):
            candidate = Path(entry) / cmd
            if candidate.is_file():
                return str(candidate)
        return None

    monkeypatch.setattr(environment_mod.shutil, "which", fake_which)
    monkeypatch.setattr(venv_mod.shutil, "which", fake_which)
    monkeypatch.setattr(environment_mod.sys, "platform", "win32")
    monkeypatch.setattr(venv_mod.sys, "platform", "win32")

    git_bash = tmp_path / "ProgramFiles" / "Git" / "bin" / "bash.exe"
    git_bash.parent.mkdir(parents=True)
    git_bash.touch()
    assert find_bash({"ProgramFiles": str(tmp_path / "ProgramFiles")}) == str(git_bash)

    cli_dir = tmp_path / "cli"
    cli_dir.mkdir()
    opencode = cli_dir / "opencode"
    opencode.touch()
    opencode.chmod(0o755)
    assert missing_program(HarnessKind.OPENCODE, {"Path": str(cli_dir)}) is None
    assert str(cli_dir) in seen_paths
    assert (
        missing_program(
            HarnessKind.OPENCODE,
            {"talktoharnesses_opencode_executable": str(opencode)},
        )
        is None
    )

    env = local_environment(
        {"tth_local_env": "my_var", "My_Var": "val", "Path": str(cli_dir)},
        ("OTHER_KEY",),
    )
    assert env["My_Var"] == "val"


def test_retrieve_outcome_logs_background_failure(caplog: pytest.LogCaptureFixture) -> None:
    async def boom() -> None:
        raise RuntimeError("prepare failed")

    async def run() -> None:
        task = asyncio.create_task(boom())
        task.add_done_callback(local_mod._retrieve_outcome)  # type: ignore[arg-type]
        with pytest.raises(RuntimeError):
            await task

    caplog.set_level("INFO", logger=local_mod.logger.name)
    asyncio.run(run())
    assert any("local split startup failed" in record.message for record in caplog.records)


def test_host_info_introspection(tmp_path: Path) -> None:
    manifest = tmp_path / "tth-grok" / "src" / "tth_grok" / "data" / "compatibility" / "grok.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"floor": {"platforms": ["linux"]}}))

    assert HarnessKind.GROK in kinds_on_platform(
        [HarnessKind.GROK], sources_dir=tmp_path, platform="linux"
    )
    assert HarnessKind.GROK not in kinds_on_platform(
        [HarnessKind.GROK], sources_dir=tmp_path, platform="win32"
    )

    infos = harness_host_infos(
        {"HOME": str(tmp_path), "ANTHROPIC_API_KEY": "sk-test", "PATH": ""},
        sandboxes=False,
        sources_dir=tmp_path,
        platform="linux",
    )
    by_kind = {info.kind: info for info in infos}
    assert by_kind[HarnessKind.CLAUDE].ready is True
    assert by_kind[HarnessKind.CLAUDE].signs_in is True
    assert by_kind[HarnessKind.CLAUDE].api_key_variable == "ANTHROPIC_API_KEY"
    assert by_kind[HarnessKind.HARNESS].signs_in is False
    assert by_kind[HarnessKind.OPENCODE].missing_program == "opencode"


@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX process-group grandchild check")
@pytest.mark.asyncio
async def test_shutdown_terminates_workspace_setup_descendants(
    tmp_path: Path, environ: dict[str, str]
) -> None:
    repo = tmp_path / "repo"
    (repo / ".tth").mkdir(parents=True)
    pid_file = tmp_path / "setup-child.pid"
    (repo / ".tth" / "setup.sh").write_text(
        f"{sys.executable} -c 'import time; time.sleep(60)' &\necho $! > {str(pid_file)!r}\nwait\n",
        encoding="utf-8",
    )
    local = LocalSplits(
        SandboxConfig.from_env(environ),
        environ={**environ, "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        state_dir=tmp_path / "local",
    )
    setup_task = asyncio.create_task(local.prepare_workspace(CLAUDE, str(repo)))
    deadline = time.monotonic() + 5.0
    while not pid_file.exists() or not pid_file.read_text().strip():
        assert time.monotonic() < deadline
        await asyncio.sleep(0.02)
    grandchild_pid = int(pid_file.read_text().strip())

    await local.shutdown()
    with pytest.raises((DomainError, WorkspaceSetupFailed)):
        await setup_task
    assert _gone(grandchild_pid)


@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX process-group grandchild check")
def test_post_registration_exception_in_run_local_setup_terminates_tree(
    tmp_path: Path, environ: dict[str, str]
) -> None:
    from talktoharnesses.remote.sandbox_workspace import WorkspaceSetupStarted, run_local_setup

    repo = tmp_path / "repo"
    (repo / ".tth").mkdir(parents=True)
    pid_file = tmp_path / "on-started-child.pid"
    (repo / ".tth" / "setup.sh").write_text(
        f"{sys.executable} -c 'import time; time.sleep(60)' &\necho $! > {str(pid_file)!r}\nwait\n",
        encoding="utf-8",
    )
    spawned: list[subprocess.Popen[bytes]] = []
    exited: list[subprocess.Popen[bytes]] = []

    def boom(_started: WorkspaceSetupStarted) -> None:
        deadline = time.monotonic() + 5.0
        while not pid_file.exists() or not pid_file.read_text().strip():
            assert time.monotonic() < deadline
            time.sleep(0.02)
        raise RuntimeError("on_started failed")

    with pytest.raises(RuntimeError, match="on_started failed"):
        run_local_setup(
            state_dir=tmp_path / "local",
            environ={**environ, "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            kind=CLAUDE,
            working_directory=str(repo),
            timeout=30.0,
            on_started=boom,
            on_spawn=spawned.append,
            on_exit=exited.append,
        )

    assert len(spawned) == 1
    assert exited == spawned
    assert spawned[0].poll() is not None
    grandchild_pid = int(pid_file.read_text().strip())
    assert _gone(grandchild_pid)


@pytest.mark.asyncio
async def test_shutdown_racing_with_harness_launch_leaves_no_relay_or_process(
    tmp_path: Path, environ: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    local = LocalSplits(
        SandboxConfig.from_env(environ),
        environ=environ,
        state_dir=tmp_path / "local",
    )
    split = local._splits.setdefault(HarnessKind.HARNESS, local_mod._Split(installed=True))
    in_launch = threading.Event()
    release_launch = threading.Event()
    real_env = local._environment

    def blocking_env(kind: HarnessKind, target: local_mod._Split) -> dict[str, str]:
        in_launch.set()
        release_launch.wait(timeout=5.0)
        return real_env(kind, target)

    monkeypatch.setattr(local, "_environment", blocking_env)
    port_file = tmp_path / "harness.port"
    launch_task = asyncio.create_task(
        asyncio.to_thread(local._launch, HarnessKind.HARNESS, split, port_file)
    )
    assert await asyncio.to_thread(in_launch.wait, 5.0)

    shutdown_task = asyncio.create_task(local.shutdown())
    await asyncio.sleep(0.05)
    release_launch.set()

    with pytest.raises(DomainError) as exc_info:
        await launch_task
    assert exc_info.value.details["reason"] == "shutting_down"
    await shutdown_task
    assert local._provider_relay._server is None
    assert split.process is None


def test_split_running_handles_concurrent_end_without_attribute_error() -> None:
    import threading

    class _DummyProcess:
        def poll(self) -> None:
            return None

    split = local_mod._Split()
    errors: list[BaseException] = []
    stop = threading.Event()

    def reader() -> None:
        try:
            while not stop.is_set():
                _ = split.running
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=reader)
    thread.start()
    try:
        for _ in range(5000):
            split.process = _DummyProcess()  # type: ignore[assignment]
            split.process = None
    finally:
        stop.set()
        thread.join(timeout=5.0)

    assert errors == []


@pytest.mark.asyncio
async def test_host_info_unsandboxed_ignores_managed_logins_and_sandbox_auth_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from talktoharnesses.remote.managed_logins import ManagedLogins

    home = tmp_path / "home"
    managed = ManagedLogins(home / ".local" / "state" / "talktoharnesses" / "logins").file(
        HarnessKind.CLAUDE
    )
    managed.parent.mkdir(parents=True)
    managed.write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "managed-token", "expiresAt": 9999999999999}}),
        encoding="utf-8",
    )

    env_managed_only = {"HOME": str(home), "PATH": ""}
    unsandboxed = {
        info.kind: info
        for info in harness_host_infos(
            env_managed_only, sandboxes=False, sources_dir=tmp_path, platform="linux"
        )
    }
    sandboxed = {
        info.kind: info
        for info in harness_host_infos(
            env_managed_only, sandboxes=True, sources_dir=tmp_path, platform="linux"
        )
    }
    local = LocalSplits(SandboxConfig(), environ=env_managed_only, state_dir=tmp_path / "local")
    creds = {item.kind: item for item in await local.credentials()}

    assert unsandboxed[HarnessKind.CLAUDE].ready is False
    assert creds[HarnessKind.CLAUDE].state == "unauthenticated"
    assert sandboxed[HarnessKind.CLAUDE].ready is True

    # Now add a real local CLI login alongside a nonexistent Docker-only override.
    local_login = home / ".claude" / ".credentials.json"
    local_login.parent.mkdir(parents=True)
    local_login.write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "local-token", "expiresAt": 9999999999999}}),
        encoding="utf-8",
    )
    env_with_stale_override = {
        "HOME": str(home),
        "PATH": "",
        "TTH_SANDBOX_CLAUDE_AUTH_FILE": str(tmp_path / "nonexistent.json"),
    }
    unsandboxed_with_override = {
        info.kind: info
        for info in harness_host_infos(
            env_with_stale_override, sandboxes=False, sources_dir=tmp_path, platform="linux"
        )
    }
    assert unsandboxed_with_override[HarnessKind.CLAUDE].ready is True

    # kinds_on_platform(environ=None) honors TTH_LOCAL_SPLITS_DIR in os.environ.
    custom_sources = tmp_path / "custom-sources"
    manifest = (
        custom_sources / "tth-grok" / "src" / "tth_grok" / "data" / "compatibility" / "grok.json"
    )
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"floor": {"platforms": ["linux"]}}), encoding="utf-8")
    monkeypatch.setenv("TTH_LOCAL_SPLITS_DIR", str(custom_sources))
    assert HarnessKind.GROK not in kinds_on_platform([HarnessKind.GROK], platform="win32")
