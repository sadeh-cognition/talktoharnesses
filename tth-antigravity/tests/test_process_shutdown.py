"""Real subprocess regressions for bounded and cancellation-safe finalization."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import sys
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest
from tth_types.process import ProcessExitedEvent

from tth_antigravity.runtime.handle import ProcessHandle
from tth_antigravity.shared.policy import RuntimePolicy
from tth_antigravity.shared.redaction import StreamingTextRedactor


@pytest.mark.skipif(sys.platform == "win32", reason="requires fork and process groups")
@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("force_first", [False, True])
async def test_shutdown_finalizes_when_exited_child_stderr_has_no_eof(
    cancel: bool, tmp_path: Path, force_first: bool
) -> None:
    child_file = tmp_path / "descendant.pid"
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import os,time,signal; child=os.fork(); "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN) if child == 0 else None; "
        f"open({str(child_file)!r},'w').write(str(os.getpid())) if child == 0 else None; "
        "os.close(1) if child == 0 else None; "
        "time.sleep(30) if child == 0 else os.write(2,b'secret'); "
        "os._exit(0)",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    events: list[Any] = []
    handle = ProcessHandle(
        process_id=uuid4(),
        process=process,
        policy=RuntimePolicy(),
        redactor=StreamingTextRedactor(("secret",)),
        on_lifecycle=events.append,
    )
    tasks = tuple(handle._tasks)
    try:
        async with asyncio.timeout(2):
            while process.returncode is None:
                await asyncio.sleep(0.01)
        async with asyncio.timeout(2):
            while not child_file.exists() or not child_file.read_text():
                await asyncio.sleep(0.01)
        descendant = int(child_file.read_text())
        assert not handle._exit_event.is_set()
        shutdown = asyncio.create_task(
            handle.force_terminate() if force_first else handle.shutdown(timeout=0.05)
        )
        if cancel:
            await asyncio.sleep(0)
            shutdown.cancel()
            await asyncio.sleep(0)
            shutdown.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(shutdown, 2)
        else:
            await asyncio.wait_for(shutdown, 2)
        await handle.shutdown(timeout=0.01)
        await handle.close()
        await handle.force_terminate()
        if sys.platform == "linux":
            # Orphans can remain as zombies until PID 1 reaps them; they no
            # longer execute or hold pipes. Shutdown must stop the live child.
            async with asyncio.timeout(1):
                stat = Path(f"/proc/{descendant}/stat")
                # It can be reaped at any point, also between two looks at it.
                with contextlib.suppress(FileNotFoundError, ProcessLookupError):
                    while stat.read_text().split()[2] != "Z":
                        await asyncio.sleep(0.01)
        else:
            with pytest.raises(ProcessLookupError):
                os.kill(descendant, 0)
        assert all(task.done() for task in tasks)
        assert not handle._tasks
        assert handle._exit_event.is_set()
        assert cast(Any, process)._transport.is_closing()
        assert handle.redacted_stderr_tail and "secret" not in handle.redacted_stderr_tail
        assert len([event for event in events if isinstance(event, ProcessExitedEvent)]) == 1
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await handle.shutdown(timeout=0.01)


async def test_normal_shutdown_preserves_terminal_stderr_checkpoint() -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import sys; sys.stderr.write('a secret tail')",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    checkpoints: list[str] = []

    def checkpoint(event: Any) -> None:
        if isinstance(event, ProcessExitedEvent):
            checkpoints.append(handle.redacted_stderr_tail)

    handle = ProcessHandle(
        process_id=uuid4(),
        process=process,
        policy=RuntimePolicy(),
        redactor=StreamingTextRedactor(("secret",)),
        on_lifecycle=checkpoint,
    )
    await asyncio.wait_for(handle.wait(), 2)
    await handle.shutdown(timeout=0.1)
    assert checkpoints == [handle.redacted_stderr_tail]
    assert "secret" not in checkpoints[0]
    assert "tail" in checkpoints[0]
