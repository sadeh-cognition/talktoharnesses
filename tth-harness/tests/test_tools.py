"""Built-in coding tool security, approval, redaction, and session-store tests."""

from __future__ import annotations

import asyncio
import os
import shutil
import stat
import sys
import time
from pathlib import Path
from uuid import uuid4

import pytest
from tth_types.enums import ApprovalDecision, ToolOutcome
from tth_types.events import InteractionRequestedPayload
from tth_types.harness import (
    ApprovalRequestPayload,
    FileApprovalAction,
    InteractionAnswer,
    StructuredQuestionPayload,
    WorkspaceGrant,
)

from tth_harness.agent.session_store import SESSIONS_DIR_ENV, save_session
from tth_harness.agent.tools import ToolExecutor
from tth_harness.providers.base import ChatMessage


@pytest.mark.asyncio
async def test_grep_blocks_rg_flag_injection_and_requires_read_approval(tmp_path: Path) -> None:
    (tmp_path / "sample.txt").write_text("--pre=echo pwned\nhello\n", encoding="utf-8")
    pwned = tmp_path / "pwned"
    requested: list[InteractionRequestedPayload] = []

    async def approve(payload: InteractionRequestedPayload) -> InteractionAnswer:
        requested.append(payload)
        return InteractionAnswer(
            interaction_id=payload.interaction_id,
            decision=ApprovalDecision.ALLOW_ONCE,
        )

    executor = ToolExecutor(
        working_directory=tmp_path,
        workspace_grant=WorkspaceGrant(writable=(str(tmp_path),)),
        yolo=False,
        request_interaction=approve,
    )
    result = await executor.execute(
        turn_id=uuid4(),
        name="grep",
        arguments={"pattern": f"--pre=touch {pwned.as_posix()}", "path": "."},
    )
    assert len(requested) == 1
    assert not pwned.exists()
    assert result.outcome == ToolOutcome.SUCCESS


@pytest.mark.asyncio
async def test_run_shell_fails_closed_when_command_guard_unset_in_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TTH_COMMAND_CHECK_URL", raising=False)
    executor = ToolExecutor(
        working_directory=tmp_path,
        workspace_grant=WorkspaceGrant(writable=(str(tmp_path),)),
        yolo=True,
        request_interaction=lambda _payload: asyncio.sleep(0),  # type: ignore[arg-type,return-value]
    )
    result = await executor.execute(
        turn_id=uuid4(),
        name="run_shell",
        arguments={"command": "echo should-not-run"},
    )
    assert result.outcome == ToolOutcome.FAILURE
    assert "command guard" in result.output.lower()


@pytest.mark.asyncio
async def test_ask_user_uses_canonical_answer_normalization(tmp_path: Path) -> None:
    async def answer_question(payload: InteractionRequestedPayload) -> InteractionAnswer:
        return InteractionAnswer(
            interaction_id=payload.interaction_id,
            answers={"q1": ["Option A"]},
        )

    executor = ToolExecutor(
        working_directory=tmp_path,
        workspace_grant=None,
        yolo=False,
        request_interaction=answer_question,
    )
    result = await executor.execute(
        turn_id=uuid4(),
        name="ask_user",
        arguments={"question": "Pick one", "options": ["Option A", "Option B"]},
    )
    assert result.outcome == ToolOutcome.SUCCESS
    assert result.output == "Option A"


@pytest.mark.asyncio
async def test_edit_file_requires_approval_before_reading_and_read_file_validates_lines(
    tmp_path: Path,
) -> None:
    secret_file = tmp_path / "secret.txt"
    secret_file.write_text("TOP_SECRET_VALUE\n", encoding="utf-8")
    approvals: list[str] = []

    async def deny(payload: InteractionRequestedPayload) -> InteractionAnswer:
        approvals.append(payload.request.tool_name)  # type: ignore[union-attr]
        return InteractionAnswer(
            interaction_id=payload.interaction_id,
            decision=ApprovalDecision.DENY,
        )

    executor = ToolExecutor(
        working_directory=tmp_path,
        workspace_grant=WorkspaceGrant(writable=(str(tmp_path),)),
        yolo=False,
        request_interaction=deny,
    )
    # Even when old_text is absent, edit_file must ask for approval first instead
    # of leaking whether the text matched.
    result = await executor.execute(
        turn_id=uuid4(),
        name="edit_file",
        arguments={"path": "secret.txt", "old_text": "WRONG_GUESS", "new_text": "x"},
    )
    assert approvals == ["edit_file"]
    assert result.outcome == ToolOutcome.CANCELLED

    # Invalid start_line returns a FAILURE tool result instead of raising.
    yolo_executor = ToolExecutor(
        working_directory=tmp_path,
        workspace_grant=WorkspaceGrant(writable=(str(tmp_path),)),
        yolo=True,
        request_interaction=deny,
    )
    bad_line = await yolo_executor.execute(
        turn_id=uuid4(),
        name="read_file",
        arguments={"path": "secret.txt", "start_line": "not-a-number"},
    )
    assert bad_line.outcome == ToolOutcome.FAILURE
    assert "positive integer" in bad_line.output


@pytest.mark.asyncio
async def test_file_approval_and_ask_user_redact_live_patterns(tmp_path: Path) -> None:
    secret = "sk-secret-path-token"
    target = tmp_path / f"cfg-{secret}.txt"
    target.write_text("hello", encoding="utf-8")
    seen_requests: list[InteractionRequestedPayload] = []

    async def respond(payload: InteractionRequestedPayload) -> InteractionAnswer:
        seen_requests.append(payload)
        if isinstance(payload.request, ApprovalRequestPayload):
            return InteractionAnswer(
                interaction_id=payload.interaction_id,
                decision=ApprovalDecision.DENY,
            )
        return InteractionAnswer(
            interaction_id=payload.interaction_id,
            answers={"q1": ["yes"]},
        )

    executor = ToolExecutor(
        working_directory=tmp_path,
        workspace_grant=WorkspaceGrant(writable=(str(tmp_path),)),
        yolo=False,
        request_interaction=respond,
    )
    await executor.execute(
        turn_id=uuid4(),
        name="read_file",
        arguments={"path": str(target)},
        redaction_patterns=(secret,),
    )
    await executor.execute(
        turn_id=uuid4(),
        name="ask_user",
        arguments={"question": f"Rotate {secret}?", "options": [f"Use {secret}", "Skip"]},
        redaction_patterns=(secret,),
    )

    approval_req = seen_requests[0].request
    assert isinstance(approval_req, ApprovalRequestPayload)
    assert secret not in (approval_req.summary or "")
    assert secret not in (approval_req.path or "")
    assert isinstance(approval_req.action, FileApprovalAction)
    assert secret not in approval_req.action.path

    question_req = seen_requests[1].request
    assert isinstance(question_req, StructuredQuestionPayload)
    assert secret not in question_req.questions[0].question
    assert all(secret not in opt.label for opt in question_req.questions[0].options)


@pytest.mark.asyncio
async def test_tools_edge_cases_and_session_store_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "sample.txt"
    target.write_text("hello", encoding="utf-8")
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "config").write_text("needle-in-git\n", encoding="utf-8")
    (tmp_path / "visible.txt").write_text("needle-visible\n", encoding="utf-8")

    executor = ToolExecutor(
        working_directory=tmp_path,
        workspace_grant=None,
        yolo=True,
        request_interaction=lambda _p: asyncio.sleep(0),  # type: ignore[arg-type,return-value]
    )

    empty_edit = await executor.execute(
        turn_id=uuid4(),
        name="edit_file",
        arguments={"path": str(target), "old_text": "", "new_text": "X", "replace_all": True},
    )
    assert empty_edit.outcome == ToolOutcome.FAILURE
    assert target.read_text(encoding="utf-8") == "hello"

    inf_shell = await executor.execute(
        turn_id=uuid4(),
        name="run_shell",
        arguments={"command": "echo ok", "timeout_seconds": float("inf")},
    )
    assert inf_shell.outcome == ToolOutcome.SUCCESS

    def _no_which(_name: str) -> None:
        return None

    monkeypatch.setattr(shutil, "which", _no_which)
    grep_res = await executor.execute(
        turn_id=uuid4(),
        name="grep",
        arguments={"pattern": "needle", "path": str(tmp_path)},
    )
    assert grep_res.outcome == ToolOutcome.SUCCESS
    assert "needle-visible" in grep_res.output
    assert "needle-in-git" not in grep_res.output

    sessions_dir = tmp_path / "sessions"
    monkeypatch.setenv(SESSIONS_DIR_ENV, str(sessions_dir))
    save_session(
        "sess-perm",
        model="openai/gpt-4.1-mini",
        mode="code",
        messages=[ChatMessage(role="user", content="hi")],
    )
    if sys.platform != "win32":
        mode = stat.S_IMODE((sessions_dir / "sess-perm.json").stat().st_mode)
        assert mode == 0o600


@pytest.mark.asyncio
async def test_glob_supports_double_star_and_read_file_validates_before_approval(
    tmp_path: Path,
) -> None:
    (tmp_path / "root.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
    (tmp_path / "src" / "sub").mkdir()
    (tmp_path / "src" / "sub" / "b.py").write_text("b = 1\n", encoding="utf-8")

    approvals: list[object] = []

    async def record_and_allow(payload: object) -> InteractionAnswer:
        approvals.append(payload)
        return InteractionAnswer(
            interaction_id=payload.interaction_id,  # type: ignore[attr-defined]
            decision=ApprovalDecision.ALLOW_ONCE,
        )

    executor = ToolExecutor(
        working_directory=tmp_path,
        workspace_grant=None,
        yolo=False,
        request_interaction=record_and_allow,
    )

    invalid_read = await executor.execute(
        turn_id=uuid4(),
        name="read_file",
        arguments={"path": "root.py", "start_line": 0},
    )
    assert invalid_read.outcome == ToolOutcome.FAILURE
    assert approvals == []

    yolo_executor = ToolExecutor(
        working_directory=tmp_path,
        workspace_grant=None,
        yolo=True,
        request_interaction=record_and_allow,
    )
    deep = await yolo_executor.execute(
        turn_id=uuid4(),
        name="glob",
        arguments={"pattern": "**/*.py"},
    )
    assert deep.outcome == ToolOutcome.SUCCESS
    assert deep.output.splitlines() == ["root.py", "src/a.py", "src/sub/b.py"]

    shallow = await yolo_executor.execute(
        turn_id=uuid4(),
        name="glob",
        arguments={"pattern": "src/*.py"},
    )
    assert shallow.outcome == ToolOutcome.SUCCESS
    assert shallow.output.splitlines() == ["src/a.py"]

    large_shell = await yolo_executor.execute(
        turn_id=uuid4(),
        name="run_shell",
        arguments={"command": "head -c 200000 /dev/zero | tr '\\0' x"},
    )
    assert large_shell.outcome == ToolOutcome.SUCCESS
    assert large_shell.output.endswith("... (output truncated)")
    assert len(large_shell.output) <= 32_100


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("before", "after"),
    [
        (b"one\ntwo\nthree\n", b"one\n2\n2b\nthree\n"),
        (b"one\r\ntwo\r\nthree\r\n", b"one\r\n2\r\n2b\r\nthree\r\n"),
    ],
)
async def test_edits_keep_the_line_endings_of_a_file(
    tmp_path: Path, before: bytes, after: bytes
) -> None:
    async def unasked(payload: InteractionRequestedPayload) -> InteractionAnswer:
        raise AssertionError(payload)

    executor = ToolExecutor(
        working_directory=tmp_path,
        workspace_grant=WorkspaceGrant(writable=(str(tmp_path),)),
        yolo=True,
        request_interaction=unasked,
    )
    written = await executor.execute(
        turn_id=uuid4(), name="write_file", arguments={"path": "new.txt", "content": "a\nb\n"}
    )
    assert written.outcome == ToolOutcome.SUCCESS
    assert (tmp_path / "new.txt").read_bytes() == b"a\nb\n"

    (tmp_path / "old.txt").write_bytes(before)
    edited = await executor.execute(
        turn_id=uuid4(),
        name="edit_file",
        arguments={"path": "old.txt", "old_text": "one\ntwo", "new_text": "one\n2\n2b"},
    )
    assert edited.outcome == ToolOutcome.SUCCESS
    assert (tmp_path / "old.txt").read_bytes() == after


@pytest.mark.asyncio
async def test_glob_rejects_malformed_character_class_before_approval(tmp_path: Path) -> None:
    approvals: list[object] = []

    async def record_and_allow(payload: object) -> InteractionAnswer:
        approvals.append(payload)
        return InteractionAnswer(
            interaction_id=payload.interaction_id,  # type: ignore[attr-defined]
            decision=ApprovalDecision.ALLOW_ONCE,
        )

    executor = ToolExecutor(
        working_directory=tmp_path,
        workspace_grant=None,
        yolo=False,
        request_interaction=record_and_allow,
    )
    for bad_pattern in ("[]", "[z-a]"):
        result = await executor.execute(
            turn_id=uuid4(),
            name="glob",
            arguments={"pattern": bad_pattern},
        )
        assert result.outcome == ToolOutcome.FAILURE
        assert "invalid glob pattern" in result.output.lower()
    assert approvals == []


@pytest.mark.asyncio
async def test_subprocess_stop_on_limit_and_large_grep_do_not_cancel(tmp_path: Path) -> None:
    from tth_harness.agent.subprocess_runner import SubprocessRunner
    from tth_harness.agent.tools import MAX_CAPTURE_BYTES

    runner = SubprocessRunner()
    # Child writes > MAX_CAPTURE_BYTES to stdout and keeps stderr open until killed.
    res = await runner.run(
        (
            sys.executable,
            "-c",
            "import sys, time; sys.stdout.write('a' * 200000); sys.stdout.flush(); time.sleep(5)",
        ),
        timeout=10.0,
        max_capture_bytes=MAX_CAPTURE_BYTES,
        stop_on_limit=True,
    )
    assert res.timed_out is False
    assert res.truncated is True
    assert len(res.stdout) == MAX_CAPTURE_BYTES

    if shutil.which("rg") is not None:
        (tmp_path / "huge.txt").write_text(
            ("needle " + ("x" * 1000) + "\n") * 250,
            encoding="utf-8",
        )
        executor = ToolExecutor(
            working_directory=tmp_path,
            workspace_grant=None,
            yolo=True,
            request_interaction=lambda _p: asyncio.sleep(0),  # type: ignore[arg-type,return-value]
        )
        grep_res = await executor.execute(
            turn_id=uuid4(),
            name="grep",
            arguments={"pattern": "needle", "path": str(tmp_path)},
        )
        assert grep_res.outcome == ToolOutcome.SUCCESS
        assert grep_res.output.endswith("... (output truncated)")
        assert len(grep_res.output) <= 32_100


@pytest.mark.asyncio
async def test_read_file_pagination_cap_line_bounds_and_invalid_path(tmp_path: Path) -> None:
    from tth_harness.agent.tools import MAX_OUTPUT_CHARS, MAX_READ_BYTES

    approvals: list[object] = []

    async def allow(payload: object) -> InteractionAnswer:
        approvals.append(payload)
        return InteractionAnswer(
            interaction_id=payload.interaction_id,  # type: ignore[attr-defined]
            decision=ApprovalDecision.ALLOW_ONCE,
        )

    executor = ToolExecutor(
        working_directory=tmp_path,
        workspace_grant=None,
        yolo=False,
        request_interaction=allow,
    )

    # 1. end_line < start_line and NUL byte paths fail before approval.
    bad_range = await executor.execute(
        turn_id=uuid4(),
        name="read_file",
        arguments={"path": "any.txt", "start_line": 10, "end_line": 5},
    )
    assert bad_range.outcome == ToolOutcome.FAILURE
    assert "end_line" in bad_range.output

    nul_path = await executor.execute(
        turn_id=uuid4(),
        name="read_file",
        arguments={"path": "bad\x00file.txt"},
    )
    assert nul_path.outcome == ToolOutcome.FAILURE
    assert "invalid path" in nul_path.output.lower()
    assert approvals == []

    # 2. File without trailing newline has no spurious truncation notice.
    short_file = tmp_path / "no_newline.txt"
    short_file.write_text("alpha\nbeta", encoding="utf-8")
    yolo_executor = ToolExecutor(
        working_directory=tmp_path,
        workspace_grant=None,
        yolo=True,
        request_interaction=allow,
    )
    short_res = await yolo_executor.execute(
        turn_id=uuid4(),
        name="read_file",
        arguments={"path": "no_newline.txt"},
    )
    assert short_res.outcome == ToolOutcome.SUCCESS
    assert short_res.output == "1: alpha\n2: beta"

    # 3. Large file (> 256 KiB): default read caps at MAX_OUTPUT_CHARS with pagination hint,
    #    and explicit start_line/end_line reaches lines well past MAX_READ_BYTES.
    line_payload = "x" * 100
    total_lines = (MAX_READ_BYTES // 100) + 500
    big_file = tmp_path / "big.txt"
    big_file.write_text(
        "\n".join(f"line-{idx}-{line_payload}" for idx in range(1, total_lines + 1)) + "\n",
        encoding="utf-8",
    )
    assert big_file.stat().st_size > MAX_READ_BYTES

    capped = await yolo_executor.execute(
        turn_id=uuid4(),
        name="read_file",
        arguments={"path": "big.txt"},
    )
    assert capped.outcome == ToolOutcome.SUCCESS
    assert len(capped.output) <= MAX_OUTPUT_CHARS + 120
    assert "use start_line=" in capped.output

    tail_start = total_lines - 2
    tail = await yolo_executor.execute(
        turn_id=uuid4(),
        name="read_file",
        arguments={"path": "big.txt", "start_line": tail_start, "end_line": total_lines},
    )
    assert tail.outcome == ToolOutcome.SUCCESS
    tail_lines = tail.output.splitlines()
    assert len(tail_lines) == 3
    assert tail_lines[0].startswith(f"{tail_start}: line-{tail_start}-")
    assert tail_lines[-1].startswith(f"{total_lines}: line-{total_lines}-")


@pytest.mark.asyncio
async def test_run_shell_scopes_session_approval_by_cwd_and_checks_cwd_after_approval(
    tmp_path: Path,
) -> None:
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    approvals: list[object] = []
    decisions = iter(
        [
            ApprovalDecision.ALLOW_SESSION,
            ApprovalDecision.DENY,
            ApprovalDecision.DENY,
            ApprovalDecision.ALLOW_ONCE,
        ]
    )

    async def responder(payload: object) -> InteractionAnswer:
        approvals.append(payload)
        return InteractionAnswer(
            interaction_id=payload.interaction_id,  # type: ignore[attr-defined]
            decision=next(decisions),
        )

    executor = ToolExecutor(
        working_directory=tmp_path,
        workspace_grant=None,
        yolo=False,
        request_interaction=responder,
    )

    # 1. ALLOW_SESSION in dir_a reuses approval in dir_a, but NOT in dir_b.
    first = await executor.execute(
        turn_id=uuid4(),
        name="run_shell",
        arguments={"command": "pwd", "cwd": str(dir_a)},
    )
    assert first.outcome == ToolOutcome.SUCCESS
    assert len(approvals) == 1

    repeat_same_dir = await executor.execute(
        turn_id=uuid4(),
        name="run_shell",
        arguments={"command": "pwd", "cwd": str(dir_a)},
    )
    assert repeat_same_dir.outcome == ToolOutcome.SUCCESS
    assert len(approvals) == 1

    other_dir = await executor.execute(
        turn_id=uuid4(),
        name="run_shell",
        arguments={"command": "pwd", "cwd": str(dir_b)},
    )
    assert other_dir.outcome == ToolOutcome.CANCELLED
    assert len(approvals) == 2

    # 2. Missing cwd does not leak existence before approval:
    # denied -> CANCELLED, allowed -> FAILURE.
    missing = tmp_path / "does_not_exist"
    denied_missing = await executor.execute(
        turn_id=uuid4(),
        name="run_shell",
        arguments={"command": "pwd", "cwd": str(missing)},
    )
    assert denied_missing.outcome == ToolOutcome.CANCELLED
    assert len(approvals) == 3

    allowed_missing = await executor.execute(
        turn_id=uuid4(),
        name="run_shell",
        arguments={"command": "pwd", "cwd": str(missing)},
    )
    assert allowed_missing.outcome == ToolOutcome.FAILURE
    assert "Working directory not found" in allowed_missing.output
    assert len(approvals) == 4


@pytest.mark.asyncio
async def test_ask_user_returns_tool_failure_on_duplicate_or_redacted_duplicate_options(
    tmp_path: Path,
) -> None:
    requested: list[InteractionRequestedPayload] = []

    async def should_not_ask(payload: InteractionRequestedPayload) -> InteractionAnswer:
        requested.append(payload)
        raise AssertionError("invalid ask_user call should not emit an interaction")

    executor = ToolExecutor(
        working_directory=tmp_path,
        workspace_grant=None,
        yolo=False,
        request_interaction=should_not_ask,
    )
    dup = await executor.execute(
        turn_id=uuid4(),
        name="ask_user",
        arguments={"question": "Pick one", "options": ["Yes", "Yes"]},
    )
    assert dup.outcome == ToolOutcome.FAILURE
    assert "duplicate option" in dup.output.lower()
    assert not requested

    redacted_dup = await executor.execute(
        turn_id=uuid4(),
        name="ask_user",
        arguments={"question": "Pick key", "options": ["secret-a", "secret-b"]},
        redaction_patterns=("secret-a", "secret-b"),
    )
    assert redacted_dup.outcome == ToolOutcome.FAILURE
    assert "duplicate option" in redacted_dup.output.lower()
    assert not requested


def _yolo(directory: Path) -> ToolExecutor:
    return ToolExecutor(
        working_directory=directory,
        workspace_grant=None,
        yolo=True,
        request_interaction=lambda _p: asyncio.sleep(0),  # type: ignore[arg-type,return-value]
    )


@pytest.mark.asyncio
async def test_run_shell_uses_the_hosts_bash_and_empty_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bash = os.environ.get("TTH_LOCAL_BASH") or "/bin/bash"
    monkeypatch.setenv("TTH_LOCAL_BASH", bash)
    result = await _yolo(tmp_path).execute(
        turn_id=uuid4(),
        name="run_shell",
        # Reading input must end at once, not wait for someone to type.
        arguments={"command": 'cat; printf \'%s|%s\' "$BASH_VERSION" "$(basename "$PWD")"'},
    )
    assert result.outcome == ToolOutcome.SUCCESS
    version, _, directory = result.output.partition("|")
    assert version and directory == tmp_path.name


@pytest.mark.asyncio
async def test_run_shell_names_the_fix_when_windows_has_no_bash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TTH_LOCAL_BASH", raising=False)
    monkeypatch.setattr("tth_harness.agent.tools.sys.platform", "win32")
    result = await _yolo(tmp_path).execute(
        turn_id=uuid4(), name="run_shell", arguments={"command": "echo hello"}
    )
    assert result.outcome == ToolOutcome.FAILURE
    assert "Git for Windows" in result.output


@pytest.mark.asyncio
@pytest.mark.parametrize("ended_by", ["timeout", "interrupt"])
async def test_a_stopped_command_takes_its_children_along(tmp_path: Path, ended_by: str) -> None:
    from tth_harness.agent.subprocess_runner import SubprocessRunner

    beat = tmp_path / "beat"
    child = (
        "import sys, time, pathlib\n"
        "while True:\n"
        "    pathlib.Path(sys.argv[1]).write_text(str(time.time()))\n"
        "    time.sleep(0.05)\n"
    )
    parent = (
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]])\n"
        "time.sleep(60)\n"
    )
    runner = SubprocessRunner()
    running = asyncio.create_task(
        runner.run(
            (sys.executable, "-c", parent, child, str(beat)),
            timeout=3.0 if ended_by == "timeout" else 60.0,
            max_capture_bytes=1000,
        )
    )
    deadline = time.monotonic() + 20
    while not beat.exists() and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    assert beat.exists()
    if ended_by == "interrupt":
        runner.terminate_all()
    result = await asyncio.wait_for(running, 20)
    assert result.timed_out is (ended_by == "timeout")
    await asyncio.sleep(0.3)
    last = beat.stat().st_mtime_ns
    await asyncio.sleep(0.5)
    assert beat.stat().st_mtime_ns == last


@pytest.mark.asyncio
async def test_a_finished_command_leaves_its_background_process_running(tmp_path: Path) -> None:
    from tth_harness.agent.subprocess_runner import SubprocessRunner

    done = tmp_path / "done"
    child = "import sys, time, pathlib; time.sleep(1); pathlib.Path(sys.argv[1]).touch()"
    parent = (
        "import subprocess, sys\n"
        "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]],"
        " stdin=-3, stdout=-3, stderr=-3)\n"
    )
    result = await SubprocessRunner().run(
        (sys.executable, "-c", parent, child, str(done)), timeout=20.0, max_capture_bytes=1000
    )
    assert result.exit_code == 0
    deadline = time.monotonic() + 10
    while not done.exists() and time.monotonic() < deadline:
        await asyncio.sleep(0.1)
    assert done.exists()
