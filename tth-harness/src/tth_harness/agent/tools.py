"""Workspace-scoped coding-agent tools with approval and command-guard enforcement."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import math
import os
import re
import shutil
import signal
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from tth_types.enums import ApprovalDecision, FileOperation, InteractionKind, ToolOutcome
from tth_types.events import InteractionRequestedPayload
from tth_types.harness import (
    ApprovalRequestPayload,
    CommandApprovalAction,
    FileApprovalAction,
    InteractionAnswer,
    StructuredQuestionPayload,
    WorkspaceGrant,
)

from tth_harness.providers.base import ToolDefinition
from tth_harness.shared.command_check import command_allowed, command_check_url
from tth_harness.shared.questions import canonical_answer_values, canonical_questions
from tth_harness.shared.redaction import redact

MAX_READ_BYTES = 256 * 1024
MAX_OUTPUT_CHARS = 32_000
MAX_CAPTURE_BYTES = MAX_OUTPUT_CHARS * 4
DEFAULT_SHELL_TIMEOUT = 120.0
MAX_SHELL_TIMEOUT = 600.0
DEFAULT_GREP_TIMEOUT = 30.0
_IGNORED_DIRS = frozenset({".git", "node_modules", ".venv", "__pycache__"})
_STREAM_CHUNK_BYTES = 8192

RequestInteraction = Callable[[InteractionRequestedPayload], Awaitable[InteractionAnswer]]


BUILTIN_TOOL_DEFINITIONS: tuple[ToolDefinition, ...] = (
    ToolDefinition(
        name="read_file",
        description=(
            "Read text contents of a file, optionally specifying 1-based start_line and end_line."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "File path (relative to working directory or absolute).",
                },
                "start_line": {"type": "integer", "minimum": 1},
                "end_line": {"type": "integer", "minimum": 1},
            },
            "required": ["path"],
        },
    ),
    ToolDefinition(
        name="write_file",
        description="Create or overwrite a file inside the writable workspace.",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["path", "content"],
        },
    ),
    ToolDefinition(
        name="edit_file",
        description="Replace an exact occurrence of old_text with new_text in a writable file.",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "old_text": {"type": "string"},
                "new_text": {"type": "string"},
                "replace_all": {"type": "boolean"},
            },
            "required": ["path", "old_text", "new_text"],
        },
    ),
    ToolDefinition(
        name="glob",
        description="Find files matching a glob pattern under a directory.",
        parameters={
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Glob pattern such as '**/*.py'."},
                "path": {
                    "type": "string",
                    "description": "Base directory (default: working directory).",
                },
            },
            "required": ["pattern"],
        },
    ),
    ToolDefinition(
        name="grep",
        description="Search file contents using a regular expression.",
        parameters={
            "type": "object",
            "properties": {
                "pattern": {"type": "string"},
                "path": {
                    "type": "string",
                    "description": "File or directory to search (default: working directory).",
                },
            },
            "required": ["pattern"],
        },
    ),
    ToolDefinition(
        name="run_shell",
        description="Execute a shell command in the working directory.",
        parameters={
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "cwd": {"type": "string"},
                "timeout_seconds": {"type": "number", "minimum": 1, "maximum": 600},
            },
            "required": ["command"],
        },
    ),
    ToolDefinition(
        name="ask_user",
        description="Ask the user a clarifying question when requirements are ambiguous.",
        parameters={
            "type": "object",
            "properties": {
                "question": {"type": "string"},
                "options": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "allow_other": {"type": "boolean"},
            },
            "required": ["question"],
        },
    ),
)


@dataclass(frozen=True, slots=True)
class ToolExecutionResult:
    outcome: ToolOutcome
    output: str
    exit_status: int | None = None


@dataclass(frozen=True, slots=True)
class _SubprocessResult:
    stdout: bytes
    stderr: bytes
    exit_code: int
    timed_out: bool = False
    truncated: bool = False


def _parse_positive_int(raw: Any, name: str) -> tuple[int | None, str | None]:
    if raw is None:
        return None, None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        return None, f"{name} must be a positive integer."
    return raw, None


@functools.lru_cache(maxsize=256)
def _compile_glob_pattern(pattern: str) -> tuple[re.Pattern[str], bool]:
    """Compile a POSIX glob supporting ``**`` directory wildcards.

    Returns ``(regex, has_slash)``. Patterns without ``/`` match the basename
    so ``*.py`` finds nested files; patterns containing ``/`` match the whole
    relative path so ``src/*.py`` stays single-level while ``**/*.py`` matches
    both top-level and nested files.
    """
    normalized = pattern.replace("\\", "/")
    has_slash = "/" in normalized
    parts: list[str] = ["^"]
    i = 0
    length = len(normalized)
    while i < length:
        if normalized.startswith("**/", i):
            parts.append("(?:.+/)?")
            i += 3
        elif normalized.startswith("**", i):
            parts.append(".*")
            i += 2
        elif normalized[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif normalized[i] == "?":
            parts.append("[^/]")
            i += 1
        elif normalized[i] == "[":
            close = normalized.find("]", i + 1)
            if close == -1:
                parts.append(r"\[")
                i += 1
            else:
                body = normalized[i + 1 : close]
                if body.startswith("!"):
                    body = "^" + body[1:]
                parts.append(f"[{body}]")
                i = close + 1
        else:
            parts.append(re.escape(normalized[i]))
            i += 1
    parts.append("$")
    return re.compile("".join(parts)), has_slash


def _glob_matches(rel: str, pattern: str) -> bool:
    regex, has_slash = _compile_glob_pattern(pattern)
    if has_slash:
        return regex.match(rel) is not None
    basename = rel.rsplit("/", 1)[-1]
    return regex.match(rel) is not None or regex.match(basename) is not None


def _walk_glob(base: Path, pattern: str) -> list[str]:
    matches: list[str] = []
    for root, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if d not in _IGNORED_DIRS]
        for filename in files:
            full = Path(root) / filename
            rel = full.relative_to(base).as_posix()
            if _glob_matches(rel, pattern):
                matches.append(rel)
                if len(matches) >= 500:
                    break
        if len(matches) >= 500:
            break
    matches.sort()
    return matches


def _python_grep(target: Path, regex: re.Pattern[str]) -> list[str]:
    hits: list[str] = []
    if target.is_file():
        candidate_files = [target]
    else:
        candidate_files = []
        for root, dirs, files in os.walk(target):
            dirs[:] = [d for d in dirs if d not in _IGNORED_DIRS]
            for filename in files:
                candidate_files.append(Path(root) / filename)
    for file_path in candidate_files:
        if not file_path.is_file():
            continue
        try:
            with file_path.open("rb") as stream:
                raw = stream.read(MAX_READ_BYTES)
        except OSError:
            continue
        content = raw.decode("utf-8", errors="ignore")
        for idx, line in enumerate(content.splitlines(), start=1):
            if regex.search(line):
                hits.append(f"{file_path}:{idx}:{line}")
                if len(hits) >= 200:
                    break
        if len(hits) >= 200:
            break
    return hits


async def _read_stream_capped(
    stream: asyncio.StreamReader | None,
    limit: int,
    *,
    stop_event: asyncio.Event | None = None,
) -> tuple[bytes, bool]:
    """Read from ``stream`` retaining at most ``limit`` bytes in memory.

    When ``stop_event`` is supplied, exceeding ``limit`` sets it and stops
    reading immediately so the caller can terminate the producer; otherwise
    excess bytes are drained and discarded so the child can exit cleanly.
    """
    if stream is None:
        return b"", False
    captured = bytearray()
    truncated = False
    while True:
        chunk = await stream.read(_STREAM_CHUNK_BYTES)
        if not chunk:
            break
        remaining = limit - len(captured)
        if remaining > 0:
            captured.extend(chunk[:remaining])
            if len(chunk) > remaining:
                truncated = True
        else:
            truncated = True
        if truncated and stop_event is not None:
            stop_event.set()
            break
    return bytes(captured), truncated


class ToolExecutor:
    """Executes built-in coding tools with sandbox path, approval, and guard checks."""

    def __init__(
        self,
        *,
        working_directory: Path,
        workspace_grant: WorkspaceGrant | None,
        yolo: bool,
        request_interaction: RequestInteraction,
    ) -> None:
        self.working_directory = working_directory.resolve()
        self.workspace_grant = workspace_grant
        self.yolo = yolo
        self._request_interaction = request_interaction
        self._session_allows: set[str] = set()
        self._active_processes: set[asyncio.subprocess.Process] = set()

    @staticmethod
    def _kill_process_tree(proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(ProcessLookupError):
            proc.kill()

    def terminate_processes(self) -> None:
        for proc in list(self._active_processes):
            self._kill_process_tree(proc)

    async def _run_subprocess(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        timeout: float,
        stop_on_limit: bool = False,
    ) -> _SubprocessResult:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd) if cwd is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        self._active_processes.add(proc)
        stop_event = asyncio.Event() if stop_on_limit else None

        async def _collect() -> tuple[bytes, bytes, bool]:
            stdout_task = asyncio.create_task(
                _read_stream_capped(proc.stdout, MAX_CAPTURE_BYTES, stop_event=stop_event)
            )
            stderr_task = asyncio.create_task(
                _read_stream_capped(proc.stderr, MAX_CAPTURE_BYTES, stop_event=stop_event)
            )
            try:
                if stop_event is not None:
                    stopper = asyncio.create_task(stop_event.wait())
                    both = asyncio.gather(stdout_task, stderr_task)
                    done, pending = await asyncio.wait(
                        {both, stopper}, return_when=asyncio.FIRST_COMPLETED
                    )
                    for task in pending:
                        task.cancel()
                    if stopper in done and stop_event.is_set():
                        self._kill_process_tree(proc)
                    with contextlib.suppress(asyncio.CancelledError):
                        await stopper
                    (stdout_b, out_trunc), (stderr_b, err_trunc) = await asyncio.gather(
                        stdout_task, stderr_task
                    )
                else:
                    (stdout_b, out_trunc), (stderr_b, err_trunc) = await asyncio.gather(
                        stdout_task, stderr_task
                    )
            except BaseException:
                stdout_task.cancel()
                stderr_task.cancel()
                with contextlib.suppress(BaseException):
                    await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
                raise
            await proc.wait()
            return stdout_b, stderr_b, out_trunc or err_trunc

        try:
            try:
                stdout_b, stderr_b, truncated = await asyncio.wait_for(_collect(), timeout=timeout)
            except TimeoutError:
                self._kill_process_tree(proc)
                with contextlib.suppress(BaseException):
                    await proc.wait()
                return _SubprocessResult(stdout=b"", stderr=b"", exit_code=-1, timed_out=True)
            except BaseException:
                self._kill_process_tree(proc)
                with contextlib.suppress(BaseException):
                    await proc.wait()
                raise
            return _SubprocessResult(
                stdout=stdout_b,
                stderr=stderr_b,
                exit_code=proc.returncode if proc.returncode is not None else -1,
                truncated=truncated,
            )
        finally:
            self._active_processes.discard(proc)

    def _resolve_path(self, raw_path: str) -> Path:
        candidate = Path(raw_path)
        if not candidate.is_absolute():
            candidate = self.working_directory / candidate
        return candidate.resolve()

    def _is_writable(self, path: Path) -> bool:
        if self.workspace_grant is None:
            return path == self.working_directory or path.is_relative_to(self.working_directory)
        return any(
            path == Path(root).resolve() or path.is_relative_to(Path(root).resolve())
            for root in self.workspace_grant.writable
        )

    async def _require_approval(
        self,
        *,
        turn_id: UUID,
        tool_name: str,
        summary: str,
        action: CommandApprovalAction | FileApprovalAction | None,
        session_key: str,
        path: str | None = None,
        operation: FileOperation | None = None,
        command_args: tuple[str, ...] | None = None,
        redaction_patterns: Sequence[str] = (),
    ) -> bool:
        if self.yolo or session_key in self._session_allows:
            return True
        patterns = tuple(redaction_patterns)
        redacted_action = action
        if isinstance(action, CommandApprovalAction) and patterns:
            redacted_action = CommandApprovalAction(
                argv=tuple(redact(arg, patterns) for arg in action.argv),
                command_form=action.command_form,
            )
        elif isinstance(action, FileApprovalAction) and patterns:
            redacted_action = FileApprovalAction(
                path=redact(action.path, patterns),
                operation=action.operation,
            )
        redacted_path = redact(path, patterns) if path is not None and patterns else path
        redacted_command_args = (
            tuple(redact(arg, patterns) for arg in command_args)
            if command_args is not None
            else None
        )
        interaction_id = uuid4()
        payload = InteractionRequestedPayload(
            turn_id=turn_id,
            interaction_id=interaction_id,
            kind=InteractionKind.APPROVAL,
            request=ApprovalRequestPayload(
                tool_name=tool_name,
                command_args=redacted_command_args,
                path=redacted_path,
                operation=operation,
                summary=redact(summary, patterns),
                action=redacted_action,
                available_decisions=(
                    ApprovalDecision.ALLOW_ONCE,
                    ApprovalDecision.ALLOW_SESSION,
                    ApprovalDecision.DENY,
                ),
            ),
        )
        answer = await self._request_interaction(payload)
        if answer.decision == ApprovalDecision.ALLOW_SESSION:
            self._session_allows.add(session_key)
            return True
        return answer.decision == ApprovalDecision.ALLOW_ONCE

    async def require_mcp_approval(
        self,
        *,
        turn_id: UUID,
        tool_name: str,
        summary: str,
        redaction_patterns: Sequence[str] = (),
    ) -> bool:
        return await self._require_approval(
            turn_id=turn_id,
            tool_name=tool_name,
            summary=summary,
            action=None,
            session_key=f"mcp:{tool_name}",
            redaction_patterns=redaction_patterns,
        )

    async def execute(
        self,
        *,
        turn_id: UUID,
        name: str,
        arguments: dict[str, Any],
        redaction_patterns: Sequence[str] = (),
    ) -> ToolExecutionResult:
        patterns = tuple(redaction_patterns)
        if name == "read_file":
            return await self._read_file(turn_id, arguments, patterns)
        if name == "write_file":
            return await self._write_file(turn_id, arguments, patterns)
        if name == "edit_file":
            return await self._edit_file(turn_id, arguments, patterns)
        if name == "glob":
            return await self._glob(turn_id, arguments, patterns)
        if name == "grep":
            return await self._grep(turn_id, arguments, patterns)
        if name == "run_shell":
            return await self._run_shell(turn_id, arguments, patterns)
        if name == "ask_user":
            return await self._ask_user(turn_id, arguments, patterns)
        return ToolExecutionResult(ToolOutcome.FAILURE, f"Unknown tool: {name}")

    async def _read_file(
        self, turn_id: UUID, args: dict[str, Any], redaction_patterns: Sequence[str] = ()
    ) -> ToolExecutionResult:
        raw_path = args.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            return ToolExecutionResult(ToolOutcome.FAILURE, "read_file requires a non-empty path.")
        start_val, start_err = _parse_positive_int(args.get("start_line"), "start_line")
        if start_err is not None:
            return ToolExecutionResult(ToolOutcome.FAILURE, start_err)
        end_val, end_err = _parse_positive_int(args.get("end_line"), "end_line")
        if end_err is not None:
            return ToolExecutionResult(ToolOutcome.FAILURE, end_err)
        path = self._resolve_path(raw_path)
        approved = await self._require_approval(
            turn_id=turn_id,
            tool_name="read_file",
            summary=f"Read {path}",
            action=FileApprovalAction(path=str(path), operation=FileOperation.READ),
            session_key=f"read:{path}",
            path=str(path),
            operation=FileOperation.READ,
            redaction_patterns=redaction_patterns,
        )
        if not approved:
            return ToolExecutionResult(ToolOutcome.CANCELLED, "Permission denied to read file.")
        if not path.is_file():
            return ToolExecutionResult(ToolOutcome.FAILURE, f"File not found: {path}")
        try:
            with path.open("rb") as stream:
                raw = stream.read(MAX_READ_BYTES + 1)
        except OSError as exc:
            return ToolExecutionResult(ToolOutcome.FAILURE, f"Could not read {path}: {exc}")
        truncated = len(raw) > MAX_READ_BYTES
        text = raw[:MAX_READ_BYTES].decode("utf-8", errors="replace")
        lines = text.splitlines()
        start = start_val or 1
        end = end_val if end_val is not None and end_val >= start else len(lines)
        selected = lines[start - 1 : end]
        numbered = "\n".join(f"{idx}: {line}" for idx, line in enumerate(selected, start=start))
        if truncated:
            numbered += "\n... (file truncated at 256 KiB)"
        return ToolExecutionResult(ToolOutcome.SUCCESS, numbered)

    async def _write_file(
        self, turn_id: UUID, args: dict[str, Any], redaction_patterns: Sequence[str] = ()
    ) -> ToolExecutionResult:
        raw_path = args.get("path")
        content = args.get("content")
        if not isinstance(raw_path, str) or not raw_path.strip():
            return ToolExecutionResult(ToolOutcome.FAILURE, "write_file requires path.")
        if not isinstance(content, str):
            return ToolExecutionResult(ToolOutcome.FAILURE, "write_file requires string content.")
        path = self._resolve_path(raw_path)
        if not self._is_writable(path):
            return ToolExecutionResult(
                ToolOutcome.FAILURE, f"Refused write outside writable workspace: {path}"
            )
        operation = FileOperation.MODIFY if path.exists() else FileOperation.CREATE
        approved = await self._require_approval(
            turn_id=turn_id,
            tool_name="write_file",
            summary=f"Write {path}",
            action=FileApprovalAction(path=str(path), operation=operation),
            session_key=f"write:{path}",
            path=str(path),
            operation=operation,
            redaction_patterns=redaction_patterns,
        )
        if not approved:
            return ToolExecutionResult(ToolOutcome.CANCELLED, "Permission denied to write file.")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        except OSError as exc:
            return ToolExecutionResult(ToolOutcome.FAILURE, f"Could not write {path}: {exc}")
        return ToolExecutionResult(
            ToolOutcome.SUCCESS, f"Wrote {len(content)} characters to {path}"
        )

    async def _edit_file(
        self, turn_id: UUID, args: dict[str, Any], redaction_patterns: Sequence[str] = ()
    ) -> ToolExecutionResult:
        raw_path = args.get("path")
        old_text = args.get("old_text")
        new_text = args.get("new_text")
        replace_all = bool(args.get("replace_all", False))
        if not isinstance(raw_path, str) or not raw_path.strip():
            return ToolExecutionResult(ToolOutcome.FAILURE, "edit_file requires path.")
        if not isinstance(old_text, str) or not isinstance(new_text, str):
            return ToolExecutionResult(
                ToolOutcome.FAILURE, "edit_file requires old_text and new_text strings."
            )
        if not old_text:
            return ToolExecutionResult(
                ToolOutcome.FAILURE, "edit_file requires non-empty old_text."
            )
        path = self._resolve_path(raw_path)
        if not self._is_writable(path):
            return ToolExecutionResult(
                ToolOutcome.FAILURE, f"Refused edit outside writable workspace: {path}"
            )
        approved = await self._require_approval(
            turn_id=turn_id,
            tool_name="edit_file",
            summary=f"Edit {path}",
            action=FileApprovalAction(path=str(path), operation=FileOperation.MODIFY),
            session_key=f"write:{path}",
            path=str(path),
            operation=FileOperation.MODIFY,
            redaction_patterns=redaction_patterns,
        )
        if not approved:
            return ToolExecutionResult(ToolOutcome.CANCELLED, "Permission denied to edit file.")
        if not path.is_file():
            return ToolExecutionResult(ToolOutcome.FAILURE, f"File not found: {path}")
        try:
            with path.open("rb") as stream:
                raw = stream.read(MAX_READ_BYTES + 1)
        except OSError as exc:
            return ToolExecutionResult(ToolOutcome.FAILURE, f"Could not read {path}: {exc}")
        if len(raw) > MAX_READ_BYTES:
            return ToolExecutionResult(
                ToolOutcome.FAILURE, f"File exceeds {MAX_READ_BYTES} byte edit limit: {path}"
            )
        try:
            current = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            return ToolExecutionResult(ToolOutcome.FAILURE, f"Could not decode {path}: {exc}")
        count = current.count(old_text)
        if count == 0:
            return ToolExecutionResult(ToolOutcome.FAILURE, "old_text was not found in file.")
        if count > 1 and not replace_all:
            return ToolExecutionResult(
                ToolOutcome.FAILURE,
                f"old_text matched {count} times; provide more context or set replace_all=true.",
            )
        updated = (
            current.replace(old_text, new_text)
            if replace_all
            else current.replace(old_text, new_text, 1)
        )
        try:
            path.write_text(updated, encoding="utf-8")
        except OSError as exc:
            return ToolExecutionResult(ToolOutcome.FAILURE, f"Could not write {path}: {exc}")
        return ToolExecutionResult(
            ToolOutcome.SUCCESS,
            f"Updated {path} ({count if replace_all else 1} replacement(s)).",
        )

    async def _glob(
        self, turn_id: UUID, args: dict[str, Any], redaction_patterns: Sequence[str] = ()
    ) -> ToolExecutionResult:
        pattern = args.get("pattern")
        if not isinstance(pattern, str) or not pattern.strip():
            return ToolExecutionResult(ToolOutcome.FAILURE, "glob requires a pattern.")
        base = self._resolve_path(str(args.get("path") or "."))
        approved = await self._require_approval(
            turn_id=turn_id,
            tool_name="glob",
            summary=f"List files in {base}",
            action=FileApprovalAction(path=str(base), operation=FileOperation.READ),
            session_key=f"read:{base}",
            path=str(base),
            operation=FileOperation.READ,
            redaction_patterns=redaction_patterns,
        )
        if not approved:
            return ToolExecutionResult(ToolOutcome.CANCELLED, "Permission denied to list files.")
        if not base.is_dir():
            return ToolExecutionResult(ToolOutcome.FAILURE, f"Directory not found: {base}")
        matches = await asyncio.to_thread(_walk_glob, base, pattern)
        return ToolExecutionResult(
            ToolOutcome.SUCCESS, "\n".join(matches) if matches else "(no matches)"
        )

    async def _grep(
        self, turn_id: UUID, args: dict[str, Any], redaction_patterns: Sequence[str] = ()
    ) -> ToolExecutionResult:
        pattern = args.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            return ToolExecutionResult(ToolOutcome.FAILURE, "grep requires a pattern.")
        target = self._resolve_path(str(args.get("path") or "."))
        approved = await self._require_approval(
            turn_id=turn_id,
            tool_name="grep",
            summary=f"Search {target}",
            action=FileApprovalAction(path=str(target), operation=FileOperation.READ),
            session_key=f"read:{target}",
            path=str(target),
            operation=FileOperation.READ,
            redaction_patterns=redaction_patterns,
        )
        if not approved:
            return ToolExecutionResult(ToolOutcome.CANCELLED, "Permission denied to search files.")
        if not target.exists():
            return ToolExecutionResult(ToolOutcome.FAILURE, f"Path not found: {target}")
        rg_bin = shutil.which("rg")
        if rg_bin is not None:
            proc_result = await self._run_subprocess(
                (
                    rg_bin,
                    "--no-heading",
                    "--line-number",
                    "--max-count",
                    "200",
                    "-e",
                    pattern,
                    "--",
                    str(target),
                ),
                timeout=DEFAULT_GREP_TIMEOUT,
                stop_on_limit=True,
            )
            if proc_result.timed_out:
                return ToolExecutionResult(
                    ToolOutcome.FAILURE,
                    f"Search timed out after {DEFAULT_GREP_TIMEOUT:.0f}s.",
                )
            output = proc_result.stdout.decode("utf-8", errors="replace")
            if proc_result.exit_code == 2 and not proc_result.truncated:
                return ToolExecutionResult(
                    ToolOutcome.FAILURE,
                    proc_result.stderr.decode("utf-8", errors="replace").strip(),
                )
            if len(output) > MAX_OUTPUT_CHARS or proc_result.truncated:
                output = output[:MAX_OUTPUT_CHARS] + "\n... (output truncated)"
            return ToolExecutionResult(
                ToolOutcome.SUCCESS,
                output if output else "(no matches)",
            )
        try:
            regex = re.compile(pattern)
        except re.error as exc:
            return ToolExecutionResult(ToolOutcome.FAILURE, f"Invalid regex: {exc}")
        hits = await asyncio.to_thread(_python_grep, target, regex)
        return ToolExecutionResult(
            ToolOutcome.SUCCESS, "\n".join(hits)[:MAX_OUTPUT_CHARS] if hits else "(no matches)"
        )

    async def _run_shell(
        self, turn_id: UUID, args: dict[str, Any], redaction_patterns: Sequence[str] = ()
    ) -> ToolExecutionResult:
        command = args.get("command")
        if not isinstance(command, str) or not command.strip():
            return ToolExecutionResult(ToolOutcome.FAILURE, "run_shell requires a command.")
        cwd = self._resolve_path(str(args.get("cwd") or "."))
        if not cwd.is_dir():
            return ToolExecutionResult(ToolOutcome.FAILURE, f"Working directory not found: {cwd}")
        timeout_raw = args.get("timeout_seconds")
        timeout = (
            min(float(timeout_raw), MAX_SHELL_TIMEOUT)
            if isinstance(timeout_raw, (int, float))
            and not isinstance(timeout_raw, bool)
            and math.isfinite(timeout_raw)
            and timeout_raw > 0
            else DEFAULT_SHELL_TIMEOUT
        )
        # Pre-execution project command guard runs even in yolo mode.
        # In a policy sandbox (workspace_grant present), fail closed if the
        # guard endpoint is not configured.
        check_url = command_check_url()
        if check_url is None and self.workspace_grant is not None:
            return ToolExecutionResult(
                ToolOutcome.FAILURE,
                "Command blocked: sandbox command guard is not configured.",
            )
        if check_url is not None:
            allowed = await asyncio.to_thread(command_allowed, command, str(cwd))
            if not allowed:
                return ToolExecutionResult(
                    ToolOutcome.FAILURE,
                    "Command blocked by the project's sandbox command guard.",
                )
        approved = await self._require_approval(
            turn_id=turn_id,
            tool_name="run_shell",
            summary=command,
            action=CommandApprovalAction.from_shell_line(command),
            session_key=f"shell:{command}",
            command_args=("/bin/bash", "-lc", command),
            redaction_patterns=redaction_patterns,
        )
        if not approved:
            return ToolExecutionResult(ToolOutcome.CANCELLED, "Permission denied to run command.")

        proc_result = await self._run_subprocess(
            ("/bin/bash", "-lc", command),
            cwd=cwd,
            timeout=timeout,
        )
        if proc_result.timed_out:
            return ToolExecutionResult(
                ToolOutcome.FAILURE, f"Command timed out after {timeout:.0f}s.", exit_status=-1
            )

        stdout = proc_result.stdout.decode("utf-8", errors="replace")
        stderr = proc_result.stderr.decode("utf-8", errors="replace")
        exit_code = proc_result.exit_code
        combined = stdout
        if stderr:
            combined = f"{stdout}\n[stderr]\n{stderr}" if stdout else stderr
        if len(combined) > MAX_OUTPUT_CHARS or proc_result.truncated:
            combined = combined[:MAX_OUTPUT_CHARS] + "\n... (output truncated)"
        outcome = ToolOutcome.SUCCESS if exit_code == 0 else ToolOutcome.FAILURE
        return ToolExecutionResult(
            outcome, combined or f"(exited {exit_code})", exit_status=exit_code
        )

    async def _ask_user(
        self, turn_id: UUID, args: dict[str, Any], redaction_patterns: Sequence[str] = ()
    ) -> ToolExecutionResult:
        question = args.get("question")
        if not isinstance(question, str) or not question.strip():
            return ToolExecutionResult(ToolOutcome.FAILURE, "ask_user requires a question.")
        raw_options = args.get("options")
        redacted_options: list[Any] = (
            [
                redact(opt, redaction_patterns) if isinstance(opt, str) else opt
                for opt in raw_options
            ]
            if isinstance(raw_options, list)
            else []
        )
        q_id = "q1"
        questions = canonical_questions(
            [
                {
                    "id": q_id,
                    "question": redact(question, redaction_patterns),
                    "options": redacted_options,
                    "allow_other": bool(args.get("allow_other", True)),
                }
            ]
        )
        interaction_id = uuid4()
        payload = InteractionRequestedPayload(
            turn_id=turn_id,
            interaction_id=interaction_id,
            kind=InteractionKind.STRUCTURED_QUESTION,
            request=StructuredQuestionPayload(questions=questions),
        )
        answer = await self._request_interaction(payload)
        if answer.answers is None:
            return ToolExecutionResult(ToolOutcome.CANCELLED, "User did not answer the question.")
        normalized = canonical_answer_values(answer, questions)
        return ToolExecutionResult(ToolOutcome.SUCCESS, ", ".join(normalized[q_id]))
