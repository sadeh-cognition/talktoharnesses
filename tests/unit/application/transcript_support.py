"""Service setup for transcript imports and conversation forks."""

from datetime import UTC, datetime
from pathlib import Path

from tests.runtime.fakes import FollowingAdapter, SeedReply
from tests.runtime.memory_persistence import MemoryPersistence
from tests.unit.application.service_doubles import RecordingPublisher

from talktoharnesses.application.service import TalkToHarnessesService
from talktoharnesses.domain import HarnessConfiguration, HarnessKind, ToolOutcome
from talktoharnesses.domain.transcripts import (
    TranscriptDocument,
    TranscriptMessage,
    TranscriptTool,
    TranscriptTurn,
)
from talktoharnesses.providers.registry import AdapterRegistry
from talktoharnesses.runtime.manager import RuntimeManager
from talktoharnesses.runtime.policy import RuntimePolicy


def _now() -> datetime:
    return datetime(2026, 8, 9, 12, 0, 0, tzinfo=UTC)


def _config(kind: HarnessKind, workdir: Path) -> HarnessConfiguration:
    return HarnessConfiguration(kind=kind, working_directory=str(workdir))


def _service(
    workdir: Path,
    *,
    seed_reply: SeedReply = "completed",
) -> tuple[TalkToHarnessesService, MemoryPersistence, RecordingPublisher, list[FollowingAdapter]]:
    persistence = MemoryPersistence()
    adapters: list[FollowingAdapter] = []

    def factory(kind: HarnessKind) -> FollowingAdapter:
        adapter = FollowingAdapter(kind, seed_reply=seed_reply)
        adapters.append(adapter)
        return adapter

    registry = AdapterRegistry()
    registry.register(HarnessKind.GROK, lambda: factory(HarnessKind.GROK))  # type: ignore[arg-type]
    registry.register(HarnessKind.CODEX, lambda: factory(HarnessKind.CODEX))  # type: ignore[arg-type]
    publisher = RecordingPublisher()
    runtime = RuntimeManager(
        persistence,
        registry,
        policy=RuntimePolicy(start_resume_timeout=2.0, graceful_close_timeout=0.3),
        clock=_now,
    )
    service = TalkToHarnessesService(persistence, registry, publisher, _now, runtime)
    return service, persistence, publisher, adapters


def _sample_document() -> TranscriptDocument:
    return TranscriptDocument(
        format="talktoharnesses.canonical-transcript",
        version=1,
        title="Portable",
        turns=(
            TranscriptTurn(
                entries=(
                    TranscriptMessage(role="user", text="build the thing"),
                    TranscriptMessage(role="assistant", text="done"),
                    TranscriptTool(
                        tool_name="shell",
                        arguments={"cmd": "make"},
                        outcome=ToolOutcome.SUCCESS,
                        output_tail="ok",
                    ),
                )
            ),
        ),
    )
