"""Logins TalkToHarnesses made itself (ADR 0010), one directory per kind.

A managed login is the kind's native login file, as its CLI wrote it in a
login container, kept under the proxy's own state. A sandbox's gateway reads
and refreshes it exactly as it does a login under ``$HOME``. It ranks after a
file ``TTH_SANDBOX_<KIND>_AUTH_FILE`` names and before the ``$HOME`` default
(:meth:`SandboxConfig.auth_file`).
"""

from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
from collections.abc import Mapping
from pathlib import Path

from tth_types.enums import HarnessKind

from talktoharnesses.gateway.credentials import CredentialVault
from talktoharnesses.remote.sandbox_auth import AUTH_FILE_DEFAULTS

__all__ = ["LOGIN_DIR_ENV", "ManagedLogins", "login_dir_from_env"]

LOGIN_DIR_ENV = "TTH_LOGIN_DIR"
# A login file is a small document; anything larger is not one.
MAX_LOGIN_BYTES = 1024 * 1024


def login_dir_from_env(env: Mapping[str, str]) -> str | None:
    """Where managed logins live: ``TTH_LOGIN_DIR``, else ``logins`` beside the
    sandbox state directory, else under ``$HOME``'s state; ``None`` without any."""
    explicit = env.get(LOGIN_DIR_ENV, "").strip()
    if explicit:
        return explicit
    state = env.get("TTH_SANDBOX_STATE_DIR", "").strip()
    if state:
        return str(Path(state).parent / "logins")
    home = env.get("HOME")
    return str(Path(home) / ".local/state/talktoharnesses/logins") if home else None


class ManagedLogins:
    """The managed login files under one root. Every method blocks."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def file(self, kind: HarnessKind) -> Path:
        """Where ``kind``'s managed login is kept, whether or not it exists."""
        return self.root / kind.value / AUTH_FILE_DEFAULTS[kind].target_filename

    def exists(self, kind: HarnessKind) -> bool:
        return kind in AUTH_FILE_DEFAULTS and self.file(kind).is_file()

    def adopt(self, kind: HarnessKind, content: bytes) -> None:
        """Keep ``content`` as ``kind``'s managed login, replacing any earlier one.

        Only a login a sandbox's gateway can use is kept: raises
        :class:`~talktoharnesses.gateway.credentials.MissingLogin` when the
        file holds no login of the kind (yet), and :class:`ValueError` (the
        gateway's ``UnsupportedCredential`` included) or :class:`OSError` for
        one it cannot read. Nothing changes then.
        """
        if len(content) > MAX_LOGIN_BYTES:
            raise ValueError("The login file is too large to be one.")
        target = self.file(kind)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Beside the target, so the replacement is atomic; mkdtemp is 0700.
        staging = Path(tempfile.mkdtemp(prefix=".incoming-", dir=self.root))
        try:
            candidate = staging / target.name
            descriptor = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(content)
            # Read it as a sandbox's gateway would, and keep nothing of it.
            CredentialVault(kind=kind, seed="", auth_file=candidate, api_keys={}).snapshot()
            target.parent.mkdir(exist_ok=True, mode=0o700)
            os.replace(candidate, target)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def take(self, kind: HarnessKind) -> bytes | None:
        """Atomically remove ``kind``'s managed login and return its bytes, or ``None``."""
        if kind not in AUTH_FILE_DEFAULTS or not self.root.is_dir():
            return None
        target = self.file(kind)
        staging = Path(tempfile.mkdtemp(prefix=".outgoing-", dir=self.root))
        try:
            moved = staging / target.name
            try:
                os.rename(target, moved)
            except FileNotFoundError:
                return None
            with contextlib.suppress(OSError):
                target.parent.rmdir()
            return moved.read_bytes()
        finally:
            shutil.rmtree(staging, ignore_errors=True)
