"""Persistent conversation transcript store for native session resume."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from tth_types.enums import ErrorCode
from tth_types.errors import DomainError

from tth_harness.providers.base import ChatMessage

SESSIONS_DIR_ENV = "TTH_HARNESS_SESSIONS_DIR"
DEFAULT_SESSIONS_DIR = "/data/tth-harness-sessions"


@dataclass(frozen=True, slots=True)
class StoredSession:
    native_session_id: str
    model: str | None
    mode: str
    messages: tuple[ChatMessage, ...]


def sessions_directory() -> Path:
    raw = os.environ.get(SESSIONS_DIR_ENV, "").strip()
    if raw:
        return Path(raw)
    default = Path(DEFAULT_SESSIONS_DIR)
    if default.parent.exists() and os.access(default.parent, os.W_OK):
        return default
    return Path(tempfile.gettempdir()) / "tth-harness-sessions"


def _session_file(native_session_id: str) -> Path:
    safe = "".join(ch for ch in native_session_id if ch.isalnum() or ch in ("-", "_"))
    if not safe:
        raise DomainError(ErrorCode.INVALID_STATE, "Invalid native_session_id.")
    return sessions_directory() / f"{safe}.json"


def save_session(
    native_session_id: str,
    *,
    model: str | None,
    mode: str,
    messages: Sequence[ChatMessage],
) -> None:
    path = _session_file(native_session_id)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    payload = {
        "native_session_id": native_session_id,
        "model": model,
        "mode": mode,
        "messages": [msg.to_dict() for msg in messages],
    }
    serialized = json.dumps(payload, ensure_ascii=False)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(serialized)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def load_session(native_session_id: str) -> StoredSession | None:
    path = _session_file(native_session_id)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        raw_messages = data.get("messages")
        if not isinstance(raw_messages, list):
            return None
        messages = tuple(
            ChatMessage.from_dict(item) for item in raw_messages if isinstance(item, dict)
        )
        if len(messages) != len(raw_messages):
            return None
    except (OSError, ValueError, TypeError, KeyError):
        return None
    return StoredSession(
        native_session_id=str(data.get("native_session_id") or native_session_id),
        model=data.get("model") if isinstance(data.get("model"), str) else None,
        mode=str(data.get("mode") or "code"),
        messages=messages,
    )
