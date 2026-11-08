"""Wheel/sdist content and isolated install matrix."""

from __future__ import annotations

import subprocess
import tarfile
import zipfile
from importlib.metadata import version
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = tuple(
    path.name for path in (ROOT / "src/talktoharnesses/django/migrations").glob("[0-9]*.py")
)
REQUIRED_EXTRAS = (
    "django",
    "postgres",
    "client",
    "all",
)


# The wheel depends on tth-types (a local path dependency, not on PyPI), so
# isolated installs resolve it from the dist dir via --find-links.
TTH_TYPES_ROOT = ROOT / "tth-types"

# Local packages keep their version across changes, so refresh each one to
# prevent uv from reusing a cached wheel instead of the one just built.
LOCAL_PACKAGES: dict[str, Path] = {"talktoharnesses": ROOT, "tth-types": TTH_TYPES_ROOT}


# Session scope: the build is order-independent, so interleaving these tests
# with other modules (see tests/conftest.py) must not rebuild the dist dir.
@pytest.fixture(scope="session")
def dist_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("dist")
    for project_root in LOCAL_PACKAGES.values():
        result = subprocess.run(
            ["uv", "build", "--no-sources", "--out-dir", str(out)],
            cwd=project_root,
            check=False,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr
    return out


def _wheel(dist_dir: Path) -> Path:
    wheels = list(dist_dir.glob("talktoharnesses-*.whl"))
    assert len(wheels) == 1, wheels
    return wheels[0]


def _sdist(dist_dir: Path) -> Path:
    sdists = list(dist_dir.glob("talktoharnesses-*.tar.gz"))
    assert len(sdists) == 1, sdists
    return sdists[0]


def _run_isolated(
    requirement: str, code: str, *, find_links: Path, cwd: Path | None = None
) -> None:
    result = subprocess.run(
        [
            "uv",
            "run",
            "--isolated",
            "--no-project",
            "--find-links",
            str(find_links),
            *(arg for name in LOCAL_PACKAGES for arg in ("--refresh-package", name)),
            "--with",
            requirement,
            "--",
            "python",
            "-c",
            code,
        ],
        cwd=cwd if cwd is not None else Path("/tmp"),
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_wheel_contains_package_metadata_and_py_typed(dist_dir: Path) -> None:
    wheel = _wheel(dist_dir)
    with zipfile.ZipFile(wheel) as zf:
        names = set(zf.namelist())
        assert any(n.endswith("py.typed") and "talktoharnesses" in n for n in names)
        metadata_names = [n for n in names if n.endswith(".dist-info/METADATA")]
        assert len(metadata_names) == 1
        metadata = zf.read(metadata_names[0]).decode()
        assert "Name: talktoharnesses" in metadata
        assert f"Version: {version('talktoharnesses')}" in metadata
        assert "License: MIT" in metadata or "License-Expression: MIT" in metadata
        assert "unified coding-agent harness" in metadata.lower() or "Summary:" in metadata
        for extra in REQUIRED_EXTRAS:
            assert f"Provides-Extra: {extra}" in metadata
        assert "Provides-Extra: otel" not in metadata
        for name in MIGRATIONS:
            assert any(n.endswith(f"talktoharnesses/django/migrations/{name}") for n in names), name
        forbidden_fragments = (
            "/tests/",
            ".coverage",
            "opentelemetry/sdk",
            "credentials.json",
            "/home/",
        )
        for fragment in forbidden_fragments:
            assert not any(fragment in n for n in names), fragment


def test_sdist_contains_license_readme_and_package_data(dist_dir: Path) -> None:
    sdist = _sdist(dist_dir)
    with tarfile.open(sdist, "r:gz") as tf:
        names = set(tf.getnames())
        assert any(n.endswith("LICENSE") or n.endswith("LICENSE.md") for n in names)
        assert any(n.endswith("README.md") for n in names)
        assert any(n.endswith("pyproject.toml") for n in names)
        assert any("py.typed" in n for n in names)
        for name in MIGRATIONS:
            assert any(n.endswith(f"django/migrations/{name}") for n in names), name


def test_core_wheel_installs_without_django(dist_dir: Path) -> None:
    wheel = _wheel(dist_dir)
    _run_isolated(
        str(wheel),
        """
from importlib.util import find_spec
import talktoharnesses
import talktoharnesses.domain
import talktoharnesses.application
import talktoharnesses.providers
import talktoharnesses.runtime

assert talktoharnesses.__version__
assert find_spec("django") is None
assert find_spec("jwt") is None
assert find_spec("ninja") is None
assert find_spec("psycopg") is None
assert find_spec("openai_codex") is None
assert find_spec("claude_agent_sdk") is None

# httpx is a core dependency now (remote adapters); the client imports cleanly.
import talktoharnesses.client  # noqa: F401
""",
        find_links=dist_dir,
    )


def test_client_extra_installs_without_django(dist_dir: Path) -> None:
    wheel = _wheel(dist_dir)
    _run_isolated(
        f"talktoharnesses[client] @ {wheel.as_uri()}",
        """
import asyncio
from importlib.util import find_spec
from talktoharnesses.client import APIError, AsyncTalkToHarnessesClient, ConversationStreamItem

assert find_spec("httpx") is not None
assert find_spec("django") is None
assert find_spec("ninja") is None
assert find_spec("jwt") is None
assert find_spec("psycopg") is None
assert find_spec("openai_codex") is None
assert find_spec("claude_agent_sdk") is None
assert APIError is not None
assert ConversationStreamItem is not None

async def _run() -> None:
    client = AsyncTalkToHarnessesClient("http://example.invalid/api/v1/")
    await client.aclose()

asyncio.run(_run())
""",
        find_links=dist_dir,
    )


def test_django_extra_installs_and_initializes(dist_dir: Path) -> None:
    wheel = _wheel(dist_dir)
    _run_isolated(
        f"talktoharnesses[django] @ {wheel.as_uri()}",
        """
from importlib.util import find_spec
import django
from django.apps import apps
from django.conf import settings
from django.core.checks import run_checks

settings.configure(
    SECRET_KEY="test-not-for-production",
    INSTALLED_APPS=[
        "django.contrib.contenttypes",
        "django.contrib.auth",
        "talktoharnesses.django",
    ],
    DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
)
django.setup()
assert apps.get_app_config("talktoharnesses").name == "talktoharnesses.django"
assert run_checks() == []
assert find_spec("psycopg") is None
assert find_spec("openai_codex") is None
assert find_spec("claude_agent_sdk") is None
""",
        find_links=dist_dir,
    )


def test_all_extra_installs_remote_stack_and_postgres_driver(dist_dir: Path) -> None:
    wheel = _wheel(dist_dir)
    _run_isolated(
        f"talktoharnesses[all] @ {wheel.as_uri()}",
        """
from importlib.util import find_spec
import django
from django.conf import settings
from talktoharnesses.remote.adapter import RemoteHarnessAdapter
from talktoharnesses.remote.registry import build_remote_adapter_registry
from talktoharnesses.remote.sandbox import SandboxConfig, SandboxManager
from tth_types.enums import HarnessKind

settings.configure(
    SECRET_KEY="test-not-for-production",
    INSTALLED_APPS=[
        "django.contrib.contenttypes",
        "django.contrib.auth",
        "talktoharnesses.django",
    ],
    DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
)
django.setup()
registry = build_remote_adapter_registry(SandboxManager(SandboxConfig.from_env({})))
assert isinstance(registry.create(HarnessKind.CLAUDE), RemoteHarnessAdapter)
assert find_spec("psycopg") is not None
assert find_spec("docker") is not None
""",
        find_links=dist_dir,
    )


def test_sdist_installs_and_imports(dist_dir: Path) -> None:
    sdist = _sdist(dist_dir)
    _run_isolated(
        str(sdist),
        """
import talktoharnesses
import talktoharnesses.domain
import talktoharnesses.application
import talktoharnesses.providers
import talktoharnesses.runtime

assert talktoharnesses.__version__
""",
        find_links=dist_dir,
    )
