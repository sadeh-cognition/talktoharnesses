"""What a harness inherits when it runs without a sandbox.

The proxy's own environment holds secrets no harness may see (database and
signing keys, its clients' tokens), and an operator's env file adds more under
any name. So a local split starts from the names listed here, which make up a
user's ordinary session, and nothing else.
"""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path

# Comma-separated names an operator adds for every kind.
EXTRA_ENV = "TTH_LOCAL_ENV"
BASH_ENV = "TTH_LOCAL_BASH"

_SESSION_NAMES = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "LANG",
        "LANGUAGE",
        "TZ",
        "TMPDIR",
        "TEMP",
        "TMP",
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "DBUS_SESSION_BUS_ADDRESS",
        "SSH_AUTH_SOCK",
        # Windows
        "ALLUSERSPROFILE",
        "APPDATA",
        "COMMONPROGRAMFILES",
        "COMMONPROGRAMFILES(X86)",
        "COMMONPROGRAMW6432",
        "COMPUTERNAME",
        "COMSPEC",
        "HOMEDRIVE",
        "HOMEPATH",
        "LOCALAPPDATA",
        "NUMBER_OF_PROCESSORS",
        "OS",
        "PATHEXT",
        "PROCESSOR_ARCHITECTURE",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PROGRAMW6432",
        "PSMODULEPATH",
        "PUBLIC",
        "SYSTEMDRIVE",
        "SYSTEMROOT",
        "USERDOMAIN",
        "USERNAME",
        "USERPROFILE",
        "WINDIR",
        # Network access and trusted certificates
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS",
        "NODE_USE_ENV_PROXY",
        # Where a CLI keeps its login and settings
        "CLAUDE_CONFIG_DIR",
        "CLAUDE_CODE_GIT_BASH_PATH",
        "CODEX_HOME",
        "GROK_HOME",
    }
)
_SESSION_PREFIXES = ("LC_", "XDG_")
# ``TALKTOHARNESSES_<KIND>_EXECUTABLE`` names a kind's CLI.
_EXECUTABLE_PREFIX = "TALKTOHARNESSES_"
_EXECUTABLE_SUFFIX = "_EXECUTABLE"
_TELEMETRY_NAMES = frozenset({"OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_SDK_DISABLED"})


def _is_session_name(name: str) -> bool:
    upper = name.upper()
    return (
        upper in _SESSION_NAMES
        or upper.startswith(_SESSION_PREFIXES)
        or upper in _TELEMETRY_NAMES
        or (upper.startswith(_EXECUTABLE_PREFIX) and upper.endswith(_EXECUTABLE_SUFFIX))
    )


def _without_proxy_environment(path: str) -> str:
    """``PATH`` without the proxy's virtual environment, which ``uv run`` puts
    first: a harness's ``python`` must not be the proxy's."""
    if sys.prefix == sys.base_prefix:
        return path
    own = Path(sys.prefix) / ("Scripts" if sys.platform == "win32" else "bin")
    own_name = os.path.normcase(own)
    return os.pathsep.join(
        entry
        for entry in path.split(os.pathsep)
        if not entry or os.path.normcase(os.path.normpath(entry)) != own_name
    )


def env_get(environ: Mapping[str, str], name: str) -> str | None:
    """Look up ``name`` in ``environ`` (case-insensitively on Windows)."""
    if name in environ:
        return environ[name]
    if sys.platform == "win32":
        target = name.upper()
        for key, value in environ.items():
            if key.upper() == target:
                return value
    return None


def env_path(environ: Mapping[str, str]) -> str:
    """``PATH`` from ``environ`` (matching ``Path`` on Windows); ``""`` when absent
    so ``shutil.which(..., path=env_path(environ))`` never falls back to ``os.environ``."""
    return env_get(environ, "PATH") or ""


def local_environment(environ: Mapping[str, str], names: tuple[str, ...] = ()) -> dict[str, str]:
    """The user's session variables in ``environ``, those :data:`EXTRA_ENV`
    names, and ``names``; blank values count as unset, as in Compose files."""
    raw_extra = env_get(environ, EXTRA_ENV) or ""
    extra = {name.strip() for name in raw_extra.split(",") if name.strip()}
    wanted = extra | set(names)
    if sys.platform == "win32":
        wanted_upper = {name.upper() for name in wanted}
        result = {
            name: value
            for name, value in environ.items()
            if value.strip() and (name.upper() in wanted_upper or _is_session_name(name))
        }
    else:
        result = {
            name: value
            for name, value in environ.items()
            if value.strip() and (name in wanted or _is_session_name(name))
        }
    for name in result:
        if name.upper() == "PATH":
            result[name] = _without_proxy_environment(result[name])
    return result


def put_first_on_path(environment: dict[str, str], directory: Path) -> None:
    """Change ``environment`` so its programs find those of ``directory`` first."""
    # Windows spells the variable "Path".
    name = next((name for name in environment if name.upper() == "PATH"), "PATH")
    rest = environment.get(name)
    environment[name] = os.pathsep.join([str(directory), rest] if rest else [str(directory)])


def find_bash(environ: Mapping[str, str]) -> str | None:
    """Blocking; the bash that runs ``.tth/setup.sh``.

    On Windows that is Git's: the ``bash.exe`` on ``PATH`` is usually WSL's,
    which would run the script in another system.
    """
    configured = (env_get(environ, BASH_ENV) or "").strip()
    if configured:
        return configured if Path(configured).is_file() else None
    search_path = env_path(environ)
    if sys.platform != "win32":
        return shutil.which("bash", path=search_path)
    candidates: list[Path] = []
    git = shutil.which("git", path=search_path)
    if git is not None:
        # <Git>/cmd/git.exe, <Git>/bin/git.exe or <Git>/mingw64/bin/git.exe
        candidates += [parent / "bin" / "bash.exe" for parent in Path(git).parents[1:3]]
    for variable, relative in (
        ("PROGRAMFILES", "Git/bin/bash.exe"),
        ("LOCALAPPDATA", "Programs/Git/bin/bash.exe"),
    ):
        base = (env_get(environ, variable) or "").strip()
        if base:
            candidates.append(Path(base) / relative)
    return next((str(path) for path in candidates if path.is_file()), None)
