"""What a provider itself recorded about a session, read from the sandbox's home.

TTH's own events show the model and effort TTH asked for. Where the provider
writes the model each turn ran on, and the effort it applied, into its
session files, the gate reads them from the running sandbox container
instead, so a provider that ignores a requested model or effort fails the
step rather than passing on TTH's word.
"""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, cast

from tests.live.helpers import sandbox_exec

from talktoharnesses.domain.enums import HarnessKind
from talktoharnesses.remote.docker_ops import SANDBOX_HOME

Records = list[dict[str, Any]]


@dataclass(frozen=True)
class NativeSession:
    """The model each turn ran on, in turn order, and every effort the provider
    recorded applying (``None`` where it ran on its default)."""

    turn_models: tuple[str, ...]
    efforts: tuple[str | None, ...]


def _parse(lines: list[str]) -> Records:
    """Each line's record. The provider may still be writing a file's last line,
    so that one is left out while it does not parse yet."""
    records: Records = []
    for index, line in enumerate(lines):
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            if index < len(lines) - 1:
                raise
    return records


def session_files(container: str, root: str, pattern: str, needle: str = "") -> dict[str, Records]:
    """The records of each file under ``root`` whose path matches ``pattern``, read
    in one exec. Only lines matching the ``needle`` regex leave the container."""
    # ``-print`` names each file ahead of its lines: the root is absolute, so a
    # path starts with ``/`` where a record starts with ``{``.
    script = (
        f"find {shlex.quote(root)} -path {shlex.quote(pattern)} -type f "
        f"-print -exec grep -h -E -e {shlex.quote(needle)} {{}} \\;"
    )
    exit_code, stdout, stderr = sandbox_exec(container, ["sh", "-c", script])
    assert exit_code == 0, f"reading {pattern} under {root} failed ({exit_code}): {stderr}"
    files: dict[str, list[str]] = {}
    lines: list[str] = []
    # Only newlines end a record: providers write U+2028 and the like unescaped
    # inside JSON strings, and ``splitlines`` would cut the record there.
    for line in stdout.split("\n"):
        if line.startswith("/"):
            lines = files.setdefault(line, [])
        elif line.strip():
            lines.append(line)
    # ``find -path`` lets ``*`` match ``/`` too, so it also finds a file nested
    # deeper, such as a subagent's session; each ``*`` here stays in one part.
    return {
        path: _parse(lines) for path, lines in files.items() if PurePosixPath(path).match(pattern)
    }


def _one(files: Mapping[str, Records], name: str = "") -> Records:
    """The records of the one file whose path ends with ``name``."""
    found = [path for path in files if path.endswith(name)]
    assert len(found) == 1, f"expected one session file ending {name!r}, found {found}"
    return files[found[0]]


def _named(record: Mapping[str, Any], key: str, where: str) -> str:
    """``record[key]``, which the provider writes as a non-empty string: a record
    missing it fails here, not later as a turn that ran on ``'None'``."""
    value = record.get(key)
    assert isinstance(value, str) and value, f"{where} records no {key!r}: {record}"
    return value


def codex_records(rollout: Records) -> NativeSession:
    """Codex writes a ``turn_context`` line with the turn's model and effort to the
    thread's rollout file as each turn starts."""
    contexts = [r.get("payload") or {} for r in rollout if r.get("type") == "turn_context"]
    return NativeSession(
        turn_models=tuple(_named(context, "model", "Codex turn_context") for context in contexts),
        efforts=tuple(context.get("effort") for context in contexts),
    )


def grok_records(events: Records, history: Records) -> NativeSession:
    """Grok logs each turn's selected model in ``events.jsonl``, and the reasoning
    effort of every reply in ``chat_history.jsonl``."""
    return NativeSession(
        turn_models=tuple(
            _named(event, "model_id", "Grok turn_started")
            for event in events
            if event.get("type") == "turn_started"
        ),
        efforts=tuple(
            entry.get("reasoning_effort") for entry in history if entry.get("type") == "assistant"
        ),
    )


def prime_agent_records(session: Records) -> NativeSession:
    """Prime Agent's session file names each reply's provider and model, and records
    every thinking-level change."""
    turn_models: list[str] = []
    replied = True
    for record in session:
        message = record.get("message")
        if record.get("type") != "message" or not isinstance(message, dict):
            continue
        message = cast(dict[str, Any], message)
        role = message.get("role")
        if role == "user":
            replied = False
        elif role == "assistant" and not replied:
            # A turn's first reply names the model the turn ran on.
            provider = _named(message, "provider", "Prime Agent reply")
            turn_models.append(f"{provider}/{_named(message, 'model', 'Prime Agent reply')}")
            replied = True
    return NativeSession(
        turn_models=tuple(turn_models),
        efforts=tuple(
            record.get("thinkingLevel")
            for record in session
            if record.get("type") == "thinking_level_change"
        ),
    )


def muse_records(journal: Records) -> NativeSession:
    """Muse records the model of every run (one per turn) as ``run.model.configured``
    in the session's journal, under the run's own stream and with why the run has
    that model (``startup``, ``replay``, ``model_reconfigure``); it applies no
    effort."""
    runs: dict[str, str] = {}
    for record in journal:
        if record.get("payload_type") != "run.model.configured":
            continue
        configured = (record.get("payload") or {}).get("record") or {}
        run = (configured.get("run_stream") or {}).get("id") or f"record-{len(runs)}"
        runs.setdefault(str(run), _named(configured, "model_id", "Muse run.model.configured"))
    return NativeSession(turn_models=tuple(runs.values()), efforts=())


def codex_session(container: str, native_session_id: str) -> NativeSession:
    files = session_files(
        container,
        f"{SANDBOX_HOME}/.codex/sessions",
        f"*/rollout-*-{native_session_id}.jsonl",
        "turn_context",
    )
    return codex_records(_one(files))


def grok_session(container: str, native_session_id: str) -> NativeSession:
    files = session_files(
        container,
        f"{SANDBOX_HOME}/.grok/sessions",
        f"*/{native_session_id}/*.jsonl",
        'turn_started|"assistant"',
    )
    return grok_records(_one(files, "/events.jsonl"), _one(files, "/chat_history.jsonl"))


def prime_agent_session(container: str, native_session_id: str) -> NativeSession:
    # Prime Agent's native session id is its session file's path.
    return prime_agent_records(_one(session_files(container, native_session_id, native_session_id)))


def muse_session(container: str, native_session_id: str) -> NativeSession:
    files = session_files(
        container,
        f"{SANDBOX_HOME}/.local/share/muse/sessions",
        f"*/{native_session_id}/session.jsonl",
        r"run\.model\.configured",
    )
    return muse_records(_one(files))


# agy names a turn's model with its thinking level appended (``gemini-3.8-flash-low``).
_AGY_MODEL = re.compile(r"([a-z][a-z0-9.-]*?)-(minimal|low|medium|high|xhigh|max)(?![a-z0-9.-])")

# Reads the model strings of each execution agy recorded for a conversation:
# its SQLite store keeps one ``executor_metadata`` row per turn, a protobuf
# blob that names the turn's model. agy 1.5 keeps the turn's model in field
# 10.1.28 and also lists the helper models it may delegate to, so that field
# is read first. Without it (agy 1.4), every name is scraped: a protobuf string
# is its length then its bytes, so each name is read by the length byte before
# it, as the byte after it is the next field's tag and can look like part of a
# name. Only the names leave the container.
_AGY_READER = """\
import json, re, sqlite3, sys
gemini = re.compile(rb"gemini-[0-9][a-z0-9.-]*")
model_id = re.compile(rb"[a-z][a-z0-9.-]*")
def varint(data, i):
    value = shift = 0
    while True:
        byte = data[i]; i += 1
        value |= (byte & 0x7F) << shift; shift += 7
        if not byte & 0x80:
            return value, i
def field(data, number):
    i = 0
    while i < len(data):
        key, i = varint(data, i)
        kind = key & 7
        if kind == 0:
            _, i = varint(data, i)
        elif kind == 1:
            i += 8
        elif kind == 5:
            i += 4
        elif kind == 2:
            size, i = varint(data, i)
            if i + size > len(data):
                return None
            if key >> 3 == number:
                return data[i : i + size]
            i += size
        else:
            return None
    return None
def turn_model(data):
    try:
        found = data
        for number in (10, 1, 28):
            found = field(found, number)
            if found is None:
                return None
        return found.decode() if model_id.fullmatch(found) else None
    except (IndexError, UnicodeDecodeError):
        return None
def names(data):
    model = turn_model(data)
    if model is not None:
        return [model]
    found = []
    for start in (m.start() for m in re.finditer(rb"gemini-", data)):
        size = data[start - 1] if start else 0
        chunk = data[start : start + size]
        if 0 < size < 0x80 and len(chunk) == size and gemini.fullmatch(chunk):
            found.append(chunk.decode())
    return found
con = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
rows = con.execute("select data from executor_metadata order by idx").fetchall()
print(json.dumps([names(data or b"") for (data,) in rows]))
"""


def antigravity_records(executions: list[list[str]]) -> NativeSession:
    """agy records each turn's execution with the model it ran, its thinking level
    appended (``gemini-4-argon-low``): the turn's model and the effort it applied."""
    models: list[str] = []
    efforts: list[str | None] = []
    for names in executions:
        matched = [m for name in names if (m := _AGY_MODEL.fullmatch(name))]
        assert len({m.group(0) for m in matched}) == 1, (
            f"agy recorded an execution with models {names}"
        )
        models.append(matched[0].group(1))
        efforts.append(matched[0].group(2))
    return NativeSession(turn_models=tuple(models), efforts=tuple(efforts))


def antigravity_session(container: str, native_session_id: str) -> NativeSession:
    database = f"{SANDBOX_HOME}/.gemini/antigravity-cli/conversations/{native_session_id}.db"
    exit_code, stdout, stderr = sandbox_exec(
        container, ["python3", "-I", "-c", _AGY_READER, database]
    )
    assert exit_code == 0, f"reading {database} failed ({exit_code}): {stderr}"
    return antigravity_records(json.loads(stdout))


NativeReader = Callable[[str, str], NativeSession]

# The kinds whose providers record the model of each turn in their session files.
NATIVE_READERS: Mapping[HarnessKind, NativeReader] = {
    HarnessKind.CODEX: codex_session,
    HarnessKind.GROK: grok_session,
    HarnessKind.MUSE: muse_session,
    HarnessKind.PRIME_AGENT: prime_agent_session,
    HarnessKind.ANTIGRAVITY: antigravity_session,
}
