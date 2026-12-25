"""Workspace-scoped coding-agent tools with approval and command-guard enforcement."""

from __future__ import annotations

import asyncio
import math
import os
import re
import shutil
import sys
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from tth_types.enums import ApprovalDecision, FileOperation, InteractionKind, ToolOutcome
from tth_types.errors import DomainError
from tth_types.events import InteractionRequestedPayload
from tth_types.harness import (
    ApprovalRequestPayload,
    CommandApprovalAction,
    FileApprovalAction,
    InteractionAnswer,
    StructuredQuestionPayload,
    WorkspaceGrant,
)

from tth_harness.agent.search import compile_glob_pattern, python_grep, walk_glob
from tth_harness.agent.subprocess_runner import SubprocessRunner
from tth_harness.agent.tool_schemas import BUILTIN_TOOL_DEFINITIONS
from tth_harness.shared.command_check import command_allowed, command_check_url
from tth_harness.shared.questions import canonical_answer_values, canonical_questions
from tth_harness.shared.redaction import redact

__all__ = [
    "BUILTIN_TOOL_DEFINITIONS",
    "DEFAULT_GREP_TIMEOUT",
    "DEFAULT_SHELL_TIMEOUT",
    "MAX_CAPTURE_BYTES",
    "MAX_OUTPUT_CHARS",
    "MAX_READ_BYTES",
    "MAX_SCAN_BYTES",
    "MAX_SHELL_TIMEOUT",
    "RequestInteraction",
    "ToolExecutionResult",
    "ToolExecutor",
]

MAX_READ_BYTES = 256 * 1024
MAX_SCAN_BYTES = 8 * 1024 * 1024
MAX_OUTPUT_CHARS = 32_000
MAX_CAPTURE_BYTES = MAX_OUTPUT_CHARS * 4
DEFAULT_SHELL_TIMEOUT = 120.0
MAX_SHELL_TIMEOUT = 600.0
DEFAULT_GREP_TIMEOUT = 30.0
_READ_CHUNK_BYTES = 64 * 1024

RequestInteraction = Callable[[InteractionRequestedPayload], Awaitable[InteractionAnswer]]


class _InvalidPathError(ValueError):
    """Raised when a tool path argument cannot be resolved safely."""


@dataclass(frozen=True, slots=True)
class ToolExecutionResult:
    outcome: ToolOutcome
    output: str
    exit_status: int | None = None


def _parse_positive_int(raw: Any, name: str) -> tuple[int | None, str | None]:
    if raw is None:
        return None, None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        return None, f"{name} must be a positive integer."
    return raw, None


def _read_file_slice(
    path: Path,
    *,
    start: int,
    end: int | None,
    max_output_chars: int = MAX_OUTPUT_CHARS,
    max_scan_bytes: int = MAX_SCAN_BYTES,
) -> str:
    """Stream 1-based lines ``[start, end]`` capped at ``max_output_chars``."""
    out_lines: list[str] = []
    emitted_chars = 0
    bytes_scanned = 0
    line_no = 0
    truncated_note: str | None = None
    in_continuation = False

    with path.open("rb") as stream:
        while True:
            remaining_scan = max_scan_bytes - bytes_scanned
            if remaining_scan <= 0:
                truncated_note = (
                    f"... (file scan limit of {max_scan_bytes // (1024 * 1024)} MiB "
                    f"reached at line {line_no})"
                )
                break
            chunk_limit = min(remaining_scan, _READ_CHUNK_BYTES)
            raw_piece = stream.readline(chunk_limit)
            if not raw_piece:
                break
            bytes_scanned += len(raw_piece)
            ends_line = raw_piece.endswith(b"\n")

            if not in_continuation:
                line_no += 1
                if end is not None and line_no > end:
                    break
                if line_no >= start:
                    line_text = raw_piece.rstrip(b"\r\n").decode("utf-8", errors="replace")
                    prefix = f"{line_no}: "
                    formatted = prefix + line_text
                    sep_len = 1 if out_lines else 0
                    if emitted_chars + sep_len + len(formatted) > max_output_chars:
                        if not out_lines:
                            budget = max(0, max_output_chars - len(prefix))
                            out_lines.append(prefix + line_text[:budget])
                            truncated_note = (
                                f"... (output truncated at {max_output_chars} chars; "
                                f"use start_line={line_no + 1} to continue)"
                            )
                        else:
                            truncated_note = (
                                f"... (output truncated at {max_output_chars} chars; "
                                f"use start_line={line_no} to continue)"
                            )
                        break
                    out_lines.append(formatted)
                    emitted_chars += sep_len + len(formatted)
                    if not ends_line and len(raw_piece) == chunk_limit:
                        truncated_note = (
                            f"... (line {line_no} truncated; "
                            f"use start_line={line_no + 1} to continue)"
                        )
                        break
            in_continuation = not ends_line

    body = "\n".join(out_lines)
    if truncated_note is not None:
        return f"{body}\n{truncated_note}" if body else truncated_note
    return body


def _bash() -> str | None:
    """The bash that runs commands: the one the proxy found on a host without
    sandboxes, else the image's. Windows has none of its own."""
    configured = os.environ.get("TTH_LOCAL_BASH", "").strip()
    if configured:
        return configured
    return None if sys.platform == "win32" else "/bin/bash"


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
        self._subprocesses = SubprocessRunner()

    def terminate_processes(self) -> None:
        self._subprocesses.terminate_all()

    def _resolve_path(self, raw_path: str) -> Path:
        if "\x00" in raw_path:
            raise _InvalidPathError("Path must not contain NUL bytes.")
        try:
            candidate = Path(raw_path)
            if not candidate.is_absolute():
                candidate = self.working_directory / candidate
            return candidate.resolve()
        except (ValueError, OSError) as exc:
            raise _InvalidPathError(str(exc)) from exc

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
        try:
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
        except _InvalidPathError as exc:
            return ToolExecutionResult(ToolOutcome.FAILURE, f"Invalid path: {exc}")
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
        start = start_val or 1
        if end_val is not None and end_val < start:
            return ToolExecutionResult(
                ToolOutcome.FAILURE,
                "end_line must be greater than or equal to start_line.",
            )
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
            numbered = await asyncio.to_thread(_read_file_slice, path, start=start, end=end_val)
        except OSError as exc:
            return ToolExecutionResult(ToolOutcome.FAILURE, f"Could not read {path}: {exc}")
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
            # As given: text mode would write "\r\n" for each "\n" on Windows.
            path.write_bytes(content.encode("utf-8"))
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
        if "\r\n" in current and "\n" not in current.replace("\r\n", ""):
            # ``read_file`` shows no line endings, so the model writes "\n" for them.
            old_text, new_text = (
                text.replace("\r\n", "\n").replace("\n", "\r\n") for text in (old_text, new_text)
            )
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
            path.write_bytes(updated.encode("utf-8"))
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
        try:
            compile_glob_pattern(pattern)
        except re.error as exc:
            return ToolExecutionResult(ToolOutcome.FAILURE, f"Invalid glob pattern: {exc}")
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
        matches = await asyncio.to_thread(walk_glob, base, pattern)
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
            proc_result = await self._subprocesses.run(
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
                max_capture_bytes=MAX_CAPTURE_BYTES,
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
        hits = await asyncio.to_thread(python_grep, target, regex, max_read_bytes=MAX_READ_BYTES)
        return ToolExecutionResult(
            ToolOutcome.SUCCESS, "\n".join(hits)[:MAX_OUTPUT_CHARS] if hits else "(no matches)"
        )

    async def _run_shell(
        self, turn_id: UUID, args: dict[str, Any], redaction_patterns: Sequence[str] = ()
    ) -> ToolExecutionResult:
        command = args.get("command")
        if not isinstance(command, str) or not command.strip():
            return ToolExecutionResult(ToolOutcome.FAILURE, "run_shell requires a command.")
        bash = _bash()
        if bash is None:
            return ToolExecutionResult(
                ToolOutcome.FAILURE,
                "Commands need bash, which this machine lacks. On Windows, Git for Windows "
                "brings it.",
            )
        cwd = self._resolve_path(str(args.get("cwd") or "."))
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
            session_key=f"shell:{cwd}:{command}",
            command_args=(bash, "-lc", command),
            redaction_patterns=redaction_patterns,
        )
        if not approved:
            return ToolExecutionResult(ToolOutcome.CANCELLED, "Permission denied to run command.")
        if not cwd.is_dir():
            return ToolExecutionResult(ToolOutcome.FAILURE, f"Working directory not found: {cwd}")

        proc_result = await self._subprocesses.run(
            (bash, "-lc", command),
            cwd=cwd,
            timeout=timeout,
            max_capture_bytes=MAX_CAPTURE_BYTES,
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
        try:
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
        except DomainError as exc:
            return ToolExecutionResult(
                ToolOutcome.FAILURE,
                f"Invalid ask_user arguments: {exc.message}",
            )
        interaction_id = uuid4()
        payload = InteractionRequestedPayload(
            turn_id=turn_id,
            interaction_id=interaction_id,
            kind=InteractionKind.STRUCTURED_QUESTION,
            request=StructuredQuestionPayload(questions=questions),
        )
        answer = await self._request_interaction(payload)
        if answer.decision is ApprovalDecision.CANCEL or answer.answers is None:
            return ToolExecutionResult(ToolOutcome.CANCELLED, "User did not answer the question.")
        try:
            normalized = canonical_answer_values(answer, questions)
        except DomainError as exc:
            return ToolExecutionResult(ToolOutcome.FAILURE, exc.message)
        return ToolExecutionResult(ToolOutcome.SUCCESS, ", ".join(normalized[q_id]))
