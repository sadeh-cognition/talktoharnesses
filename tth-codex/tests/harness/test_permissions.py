"""Real Git and Codex sandbox checks; no model calls."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import pytest
from codex_cli_bin import bundled_codex_path
from tth_types.harness import WorkspaceGrant

from tth_codex.harness.adapter import _codex_sandbox_params
from tth_codex.harness.permissions import TOOLCHAIN_CACHE_VARIABLES, git_workspace_config


@pytest.fixture(autouse=True)
def _no_toolchain_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    """Profiles built from ``os.environ`` add only what each test sets."""
    for variable in TOOLCHAIN_CACHE_VARIABLES:
        monkeypatch.delenv(variable, raising=False)


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    root = tmp_path / "repository"
    root.mkdir()
    git(root, "init", "-q")
    git(
        root,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@localhost",
        "commit",
        "--allow-empty",
        "-qm",
        "seed",
    )
    return root


@pytest.mark.parametrize("linked", [False, True])
def test_git_metadata_and_protected_paths(repository: Path, linked: bool) -> None:
    root = repository
    if linked:
        root = repository.parent / "linked"
        git(repository, "worktree", "add", "-qb", "feature", str(root))
    for name in (".agents", ".codex"):
        (root / name).mkdir()
        (root / name / "sentinel").write_text("unchanged")
    config = git_workspace_config(str(root))
    assert config is not None
    metadata = config["permissions"]["tth-git-workspace"]["filesystem"]
    assert set(metadata) == {
        git(root, "rev-parse", "--absolute-git-dir"),
        git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"),
    }
    overrides = [
        "-c",
        'permissions.tth-git-workspace.extends=":workspace"',
        "-c",
        "permissions.tth-git-workspace.filesystem={"
        + ",".join(
            f"{json.dumps(path)} = {json.dumps(access)}" for path, access in metadata.items()
        )
        + "}",
    ]
    # Outside /tmp: that directory is deliberately writable in :workspace.
    with TemporaryDirectory(prefix="tth-codex-denied-", dir=Path.home()) as outside:
        sentinel = Path(outside) / "sentinel"
        sentinel.write_text("unchanged")
        script = """
import errno, pathlib, subprocess, socket, sys
root = pathlib.Path.cwd()
for path in [root / '.agents/sentinel', root / '.codex/sentinel', pathlib.Path(sys.argv[1])]:
    try:
        path.write_text('overwritten')
    except OSError as exc:
        assert exc.errno in (errno.EACCES, errno.EROFS, errno.EPERM)
    else:
        raise AssertionError(f'write allowed: {path}')
try:
    socket.socket().connect(('1.1.1.1', 443))
except OSError:
    pass
else:
    raise AssertionError('direct network allowed')
(root / 'solution.py').write_text('print(1)\\n')
subprocess.run(['git', 'add', 'solution.py'], check=True)
subprocess.run(['git', '-c', 'user.name=Test', '-c', 'user.email=test@localhost',
                'commit', '-qm', 'implementation'], check=True)
"""
        result = subprocess.run(
            [
                str(bundled_codex_path()),
                "sandbox",
                "-C",
                str(root),
                "-P",
                "tth-git-workspace",
                *overrides,
                "--",
                "python3",
                "-c",
                script,
                str(sentinel),
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        assert sentinel.read_text() == "unchanged"
    assert git(root, "log", "-1", "--format=%s") == "implementation"


def test_non_repository_and_explicit_modes(tmp_path: Path, repository: Path) -> None:
    assert git_workspace_config(str(tmp_path)) is None
    for mode in ("read-only", "danger-full-access"):
        assert _codex_sandbox_params(mode, str(repository))["sandbox"].value == mode
    params = _codex_sandbox_params("workspace-write", str(repository))
    assert "sandbox" not in params
    assert params["config"]["default_permissions"] == "tth-git-workspace"


@pytest.mark.asyncio
async def test_start_and_resume_select_git_profile(
    repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from tth_codex.harness.adapter import (
        _build_broker_async_codex,
    )

    client = _build_broker_async_codex(None, yolo=True)
    requests: list[Any] = []

    async def initialized() -> None:
        pass

    async def start(params: Any) -> Any:
        requests.append(params)
        return SimpleNamespace(thread=SimpleNamespace(id="test"), model="gpt-test")

    async def resume(thread_id: str, params: Any) -> Any:
        assert thread_id == "test"
        requests.append(params)
        return SimpleNamespace(model="gpt-test")

    monkeypatch.setattr(client, "_ensure_initialized", initialized)
    monkeypatch.setattr(client._client, "thread_start", start)
    monkeypatch.setattr(client._client, "thread_resume", resume)
    grant = WorkspaceGrant(writable=(str(repository),), git_directories=("/r/.git",))
    await client.thread_start(cwd=str(repository), workspace_grant=grant, sandbox="workspace-write")
    await client.thread_resume(
        "test", cwd=str(repository), workspace_grant=grant, sandbox="workspace-write"
    )
    assert len(requests) == 2
    for request in requests:
        assert request.sandbox is None
        assert request.approval_policy.root.value == "never"
        config = request.model_dump(mode="json")["config"]
        assert config["default_permissions"] == "tth-git-workspace"
        # Exactly the grant: nothing Git reports for the working directory.
        assert config["permissions"]["tth-git-workspace"]["filesystem"] == {"/r/.git": "write"}
        assert config["permissions"]["tth-git-workspace"]["network"] == {"enabled": True}


def test_a_grant_is_applied_as_given(tmp_path: Path, repository: Path) -> None:
    """Under a policy nothing is discovered: the working directory is a
    repository here, yet only what the grant names is added."""
    grant = WorkspaceGrant(
        writable=(str(repository), "/w/sdk"),
        git_directories=("/r/sdk/.git", "/r/sdk/.git/worktrees/sdk"),
    )
    config = git_workspace_config(str(repository), grant)
    assert config is not None
    assert config["permissions"]["tth-git-workspace"]["filesystem"] == {
        "/w/sdk": "write",
        "/r/sdk/.git": "write",
        "/r/sdk/.git/worktrees/sdk": "write",
    }
    assert config["permissions"]["tth-git-workspace"]["network"] == {"enabled": True}
    # A grant that adds no path still selects the profile, for its network.
    config = git_workspace_config(str(tmp_path), WorkspaceGrant(writable=(str(tmp_path),)))
    assert config is not None
    assert config["permissions"]["tth-git-workspace"] == {
        "extends": ":workspace",
        "filesystem": {},
        "network": {"enabled": True},
    }


def test_without_a_policy_the_profile_keeps_network_denied(repository: Path) -> None:
    """Without a grant there is no policy gateway, and the sandbox's own
    network is open: the profile leaves Codex's network denial in place."""
    config = git_workspace_config(str(repository))
    assert config is not None
    assert "network" not in config["permissions"]["tth-git-workspace"]


def test_toolchain_caches_are_created_and_granted(tmp_path: Path, repository: Path) -> None:
    """The sandbox manager points uv and the package managers at ``/data``;
    those directories, and nothing else of it, join the profile with or
    without a grant, and exist before Codex applies it."""
    data = tmp_path / "data"
    environ = {
        "UV_CACHE_DIR": str(data / "uv" / "cache"),
        "npm_config_cache": str(data / "npm" / "cache"),
        "YARN_CACHE_FOLDER": "relative/yarn",
        "HOME": str(tmp_path / "home"),
    }
    caches = {str(data / "uv" / "cache"): "write", str(data / "npm" / "cache"): "write"}
    # No repository and no grant: the caches alone still select the profile.
    config = git_workspace_config(str(tmp_path), environ=environ)
    assert config is not None
    assert config["permissions"]["tth-git-workspace"]["filesystem"] == caches
    assert (data / "uv" / "cache").is_dir()
    assert (data / "npm" / "cache").is_dir()
    assert not (tmp_path / "home").exists()
    grant = WorkspaceGrant(writable=(str(repository),), git_directories=("/r/.git",))
    config = git_workspace_config(str(repository), grant, environ)
    assert config is not None
    assert config["permissions"]["tth-git-workspace"]["filesystem"] == {
        "/r/.git": "write",
        **caches,
    }


def test_a_toolchain_cache_is_writable_in_the_codex_sandbox(
    repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bundled Codex sandbox, as the adapter configures workspace write:
    uv-style writes into a granted cache directory, including ones it creates
    below it, succeed, while the cache volume's other directories stay
    read-only."""
    # Outside /tmp: that directory is deliberately writable in :workspace.
    with TemporaryDirectory(prefix="tth-codex-data-", dir=Path.home()) as data:
        cache = Path(data) / "uv" / "cache"
        monkeypatch.setenv("UV_CACHE_DIR", str(cache))
        config = _codex_sandbox_params("workspace-write", str(repository))["config"]
        metadata = config["permissions"]["tth-git-workspace"]["filesystem"]
        assert metadata[str(cache)] == "write"
        overrides = [
            "-c",
            'permissions.tth-git-workspace.extends=":workspace"',
            "-c",
            "permissions.tth-git-workspace.filesystem={"
            + ",".join(
                f"{json.dumps(path)} = {json.dumps(access)}" for path, access in metadata.items()
            )
            + "}",
        ]
        script = """
import errno, pathlib, sys
cache, data = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
(cache / 'sdists-v9' / '.lock').parent.mkdir(parents=True)
(cache / 'sdists-v9' / '.lock').write_text('')
for path in [data / 'tth' / 'state', data / 'uv' / 'other']:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('planted')
    except OSError as exc:
        assert exc.errno in (errno.EACCES, errno.EROFS, errno.EPERM), exc
    else:
        raise AssertionError(f'write allowed: {path}')
"""
        result = subprocess.run(
            [
                str(bundled_codex_path()),
                "sandbox",
                "-C",
                str(repository),
                "-P",
                "tth-git-workspace",
                *overrides,
                "--",
                "python3",
                "-c",
                script,
                str(cache),
                data,
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        assert (cache / "sdists-v9" / ".lock").exists()
        assert not (Path(data) / "tth").exists()
        assert not (Path(data) / "uv" / "other").exists()


# What the proxy's mount plan binds read-only in a companion's writable Git
# directory (talktoharnesses.remote.mount_plan.companion_protected), with the
# session's own worktree's Git directory writable inside ``worktrees``.
_SCOPE_BINDS = """
set -e
common=$1; own=$2; shift 2
for name in hooks config config.worktree modules HEAD index worktrees; do
    if [ -e "$common/$name" ]; then
        mount --bind "$common/$name" "$common/$name"
        mount -o remount,bind,ro "$common/$name" "$common/$name"
    fi
done
mount --bind "$own" "$own"
mount -o remount,bind,rw "$own" "$own"
exec "$@"
"""


def _mount_namespaces() -> bool:
    """Whether an unprivileged user may bind inside a mount namespace here."""
    try:
        return (
            subprocess.run(
                ["unshare", "--user", "--map-root-user", "--mount", "true"],
                capture_output=True,
                check=False,
                timeout=10,
            ).returncode
            == 0
        )
    except OSError:
        return False


@pytest.mark.skipif(not _mount_namespaces(), reason="needs unprivileged user and mount namespaces")
def test_a_granted_session_binds_and_reaches_a_loopback_server(repository: Path) -> None:
    """The bundled Codex sandbox, as the adapter configures it under a policy:
    a test suite's local HTTP server binds and answers. Without the policy's
    network the socket itself is refused (``EPERM``), as Agentbahn run 189's
    HTTP client tests were; the policy gateway, not Codex, then decides what
    leaves the sandbox."""
    grant = WorkspaceGrant(writable=(str(repository),))
    config = git_workspace_config(str(repository), grant)
    assert config is not None
    profile = config["permissions"]["tth-git-workspace"]
    overrides = [
        "-c",
        'permissions.tth-git-workspace.extends=":workspace"',
        "-c",
        "permissions.tth-git-workspace.filesystem={}",
        "-c",
        "permissions.tth-git-workspace.network.enabled="
        + json.dumps(profile["network"]["enabled"]),
    ]
    script = """
import socket
server = socket.socket()
server.bind(('127.0.0.1', 0))
server.listen()
client = socket.create_connection(server.getsockname(), timeout=5)
accepted, _ = server.accept()
client.sendall(b'ping')
assert accepted.recv(4) == b'ping'
"""
    result = subprocess.run(
        [
            str(bundled_codex_path()),
            "sandbox",
            "-C",
            str(repository),
            "-P",
            "tth-git-workspace",
            *overrides,
            "--",
            "python3",
            "-c",
            script,
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_a_granted_companion_worktree_commits_inside_the_scopes_binds() -> None:
    """The grant the proxy sends for a companion worktree, in the bundled
    Codex sandbox, inside the binds the scope gives the companion's Git
    directory (reproduced in a mount namespace): the session edits and
    commits there, and cannot plant a hook, configuration or another
    worktree's ``commondir`` that Git would use in the companion's other
    checkouts.
    """
    # Outside /tmp: that directory is deliberately writable in :workspace.
    with TemporaryDirectory(prefix="tth-codex-grant-", dir=Path.home()) as base:
        project = Path(base) / "project"
        project.mkdir()
        companion = Path(base) / "companion"
        companion.mkdir()
        git(companion, "init", "-q")
        git(
            companion,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@localhost",
            "commit",
            "--allow-empty",
            "-qm",
            "seed",
        )
        worktree = Path(base) / "companion-run"
        git(companion, "worktree", "add", "-qb", "run", str(worktree))
        other = Path(base) / "companion-other"
        git(companion, "worktree", "add", "-qb", "other", str(other))
        common = companion / ".git"
        own = git(worktree, "rev-parse", "--absolute-git-dir")
        grant = WorkspaceGrant(
            writable=(str(project), str(worktree)), git_directories=(str(common), own)
        )
        config = git_workspace_config(str(project), grant)
        assert config is not None
        metadata = config["permissions"]["tth-git-workspace"]["filesystem"]
        overrides = [
            "-c",
            'permissions.tth-git-workspace.extends=":workspace"',
            "-c",
            "permissions.tth-git-workspace.filesystem={"
            + ",".join(
                f"{json.dumps(path)} = {json.dumps(access)}" for path, access in metadata.items()
            )
            + "}",
        ]
        script = """
import errno, pathlib, subprocess, sys
root, common = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
for path in [
    common / 'hooks' / 'post-checkout',
    common / 'config',
    common / 'HEAD',
    common / 'worktrees' / 'companion-other' / 'commondir',
    common / 'worktrees' / 'planted' / 'commondir',
]:
    try:
        path.parent.mkdir(exist_ok=True)
        with path.open('a') as file:
            file.write('planted')
    except OSError as exc:
        assert exc.errno in (errno.EACCES, errno.EROFS, errno.EPERM, errno.ENOTDIR), exc
    else:
        raise AssertionError(f'write allowed: {path}')
(root / 'generated.ts').write_text('export {}\\n')
subprocess.run(['git', '-C', str(root), 'add', 'generated.ts'], check=True)
subprocess.run(['git', '-C', str(root), '-c', 'user.name=Test', '-c',
                'user.email=test@localhost', 'commit', '-qm', 'regenerate'], check=True)
"""
        result = subprocess.run(
            [
                "unshare",
                "--user",
                "--map-root-user",
                "--mount",
                "sh",
                "-c",
                _SCOPE_BINDS,
                "scope-binds",
                str(common),
                own,
                str(bundled_codex_path()),
                "sandbox",
                "-C",
                str(project),
                "-P",
                "tth-git-workspace",
                *overrides,
                "--",
                "python3",
                "-c",
                script,
                str(worktree),
                str(common),
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        assert git(worktree, "log", "-1", "--format=%s") == "regenerate"
        assert "planted" not in (common / "config").read_text()
        assert not (common / "hooks" / "post-checkout").exists()
        assert "planted" not in (common / "worktrees" / "companion-other" / "commondir").read_text()
        assert not (common / "worktrees" / "planted").exists()
