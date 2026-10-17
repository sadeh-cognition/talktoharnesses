"""Transcript converters and facade export/import with fake runtime."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from tests.runtime.conftest import FakeAdapter, SeedReply
from tests.runtime.memory_persistence import MemoryPersistence

from talktoharnesses.application.handoff import (
    HANDOFF_BEGIN,
    HANDOFF_END,
    HANDOFF_FOOTER,
    HANDOFF_HEADER,
    HandoffDocument,
    HandoffMessage,
    HandoffTool,
    render_handoff,
)
from talktoharnesses.application.service import TalkToHarnessesService
from talktoharnesses.application.transcripts import (
    handoff_to_transcript,
    redact_transcript,
    transcript_to_handoff,
)
from talktoharnesses.domain import (
    DomainError,
    ErrorCode,
    HarnessConfiguration,
    HarnessKind,
    MessageRole,
    ToolOutcome,
    TurnStatus,
    dump_transcript_document,
    load_transcript_document,
)
from talktoharnesses.domain.events import ConversationEvent
from talktoharnesses.domain.models import MAX_TOOL_NAME_CHARS, ConversationSnapshot, Message, Turn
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


class _ImportAdapter(FakeAdapter):
    sdk_managed = True

    def __init__(self, kind: HarnessKind, *, seed_reply: SeedReply = "completed") -> None:
        super().__init__(seed_reply=seed_reply)
        self.kind = kind


class _Publisher:
    def __init__(self) -> None:
        self.events: list[ConversationEvent] = []
        self.fail = False

    async def publish(self, events: Sequence[ConversationEvent]) -> None:
        if self.fail:
            raise RuntimeError("publisher failed")
        self.events.extend(events)


def _config(kind: HarnessKind, workdir: Path) -> HarnessConfiguration:
    return HarnessConfiguration(kind=kind, working_directory=str(workdir))


def _service(
    workdir: Path,
    *,
    seed_reply: SeedReply = "completed",
) -> tuple[TalkToHarnessesService, MemoryPersistence, _Publisher, list[_ImportAdapter]]:
    persistence = MemoryPersistence()
    adapters: list[_ImportAdapter] = []

    def factory(kind: HarnessKind) -> _ImportAdapter:
        adapter = _ImportAdapter(kind, seed_reply=seed_reply)
        adapters.append(adapter)
        return adapter

    registry = AdapterRegistry()
    registry.register(HarnessKind.GROK, lambda: factory(HarnessKind.GROK))  # type: ignore[arg-type]
    registry.register(HarnessKind.CODEX, lambda: factory(HarnessKind.CODEX))  # type: ignore[arg-type]
    publisher = _Publisher()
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


def test_converter_round_trip_preserves_content() -> None:
    document = _sample_document()
    handoff = transcript_to_handoff(document)
    restored = handoff_to_transcript(handoff, document.title)
    assert restored.title == document.title
    assert len(restored.turns) == 1
    assert [entry.model_dump(mode="json") for entry in restored.turns[0].entries] == [
        entry.model_dump(mode="json") for entry in document.turns[0].entries
    ]
    # Prospective IDs must not reuse source identity (none in the document).
    assert {entry.id for entry in handoff.entries}
    assert len({entry.turn_id for entry in handoff.entries}) == 1


def test_handoff_grouping_preserves_turn_order() -> None:
    turn_a = uuid4()
    turn_b = uuid4()
    handoff = HandoffDocument(
        entries=(
            HandoffMessage(
                id=uuid4(),
                turn_id=turn_a,
                role=MessageRole.USER,
                text="one",
                turn_order_index=1,
                order_index=1,
            ),
            HandoffTool(
                id=uuid4(),
                turn_id=turn_a,
                tool_name="t",
                outcome=ToolOutcome.SUCCESS,
                turn_order_index=1,
                order_index=2,
            ),
            HandoffMessage(
                id=uuid4(),
                turn_id=turn_b,
                role=MessageRole.USER,
                text="two",
                turn_order_index=2,
                order_index=1,
            ),
        )
    )
    document = handoff_to_transcript(handoff, "T")
    assert [turn.entries[0].text for turn in document.turns] == ["one", "two"]  # type: ignore[union-attr]
    assert document.turns[0].entries[1].type == "tool"


def test_export_shortens_a_tool_name_over_the_transcript_limit() -> None:
    # Retained before tool names were limited; Cursor titles a shell call with
    # its whole command.
    turn_id = uuid4()
    command = "python3 -c " + "x" * 300
    handoff = HandoffDocument(
        entries=(
            HandoffMessage(
                id=uuid4(),
                turn_id=turn_id,
                role=MessageRole.USER,
                text="run it",
                turn_order_index=1,
                order_index=1,
            ),
            HandoffTool(
                id=uuid4(),
                turn_id=turn_id,
                tool_name=f"`{command}`",
                arguments={"command": command},
                outcome=ToolOutcome.SUCCESS,
                turn_order_index=1,
                order_index=2,
            ),
        )
    )
    tool = handoff_to_transcript(handoff, "T").turns[0].entries[1]
    assert isinstance(tool, TranscriptTool)
    assert len(tool.tool_name) == MAX_TOOL_NAME_CHARS
    assert tool.tool_name.startswith("`python3 -c xxx") and tool.tool_name.endswith("…")
    assert tool.arguments == {"command": command}


def test_redaction_covers_all_nested_tool_strings() -> None:
    document = TranscriptDocument(
        format="talktoharnesses.canonical-transcript",
        version=1,
        title="SECRET title",
        turns=(
            TranscriptTurn(
                entries=(
                    TranscriptMessage(role="user", text="SECRET prompt"),
                    TranscriptTool(
                        tool_name="SECRET-tool",
                        arguments={
                            "SECRET-key": {"nested": ["SECRET-value", {"SECRET-inner": "clean"}]}
                        },
                        outcome=ToolOutcome.SUCCESS,
                        paths=("/SECRET/path",),
                        output_tail="SECRET output",
                    ),
                )
            ),
        ),
    )
    redacted = redact_transcript(document, ("SECRET",))
    assert "SECRET" not in dump_transcript_document(redacted)
    assert dump_transcript_document(redacted).count("[REDACTED]") >= 7


@pytest.mark.asyncio
async def test_export_from_retained_handoff(tmp_path: Path) -> None:
    service, persistence, _publisher, _adapters = _service(tmp_path)
    harness = await service.create_harness(
        "owner",
        name="a",
        configuration=_config(HarnessKind.GROK, tmp_path),
    )
    snapshot = await service.create_conversation("owner", harness.id, title="Manual Title")
    cid = snapshot.detail.conversation.id
    turn_id = uuid4()
    message_id = uuid4()
    persistence.turns[cid][turn_id] = Turn(
        id=turn_id,
        conversation_id=cid,
        status=TurnStatus.COMPLETED,
        user_message_id=message_id,
        created_at=_now(),
        completed_at=_now(),
    )
    persistence.turn_order[cid].append(turn_id)
    persistence.messages[cid][message_id] = Message(
        id=message_id,
        turn_id=turn_id,
        role=MessageRole.USER,
        text="build the thing",
        created_at=_now(),
    )
    persistence.item_order_index[cid] = {message_id: 1}

    document = await service.export_transcript("owner", cid)
    assert document.title == "Manual Title"
    assert document.turns[0].entries[0].text == "build the thing"  # type: ignore[union-attr]
    # Deterministic file form.
    assert dump_transcript_document(document) == dump_transcript_document(
        load_transcript_document(dump_transcript_document(document))
    )


@pytest.mark.asyncio
async def test_import_seeds_candidate_then_commits(tmp_path: Path) -> None:
    service, persistence, publisher, adapters = _service(tmp_path)
    harness = await service.create_harness(
        "owner",
        name="a",
        configuration=_config(HarnessKind.GROK, tmp_path),
    )
    document = _sample_document()
    created = len(adapters)

    snapshot = await service.import_transcript("owner", harness.id, document)

    assert snapshot.detail.conversation.title_manual == "Portable"
    assert snapshot.detail.conversation.id not in {UUID(int=0)}
    imported_id = snapshot.detail.conversation.id
    handoff = await persistence.read_retained_handoff(imported_id, owner_id="owner")
    assert render_handoff(handoff).splitlines() == [
        HANDOFF_HEADER,
        HANDOFF_BEGIN,
        "[user]: build the thing",
        "[assistant]: done",
        '[tool:shell] outcome=success arguments={"cmd": "make"} output=ok',
        HANDOFF_END,
        HANDOFF_FOOTER,
    ]
    assert any(event.type == "transcript_imported" for event in publisher.events)
    (adapter,) = adapters[created:]
    assert adapter.submissions
    assert "[user]: build the thing" in adapter.submissions[0].prompt
    promoted = service._runtime.get_runtime(imported_id)
    assert promoted is not None
    await service.stop()


@pytest.mark.asyncio
async def test_import_closes_candidate_when_seed_fails(tmp_path: Path) -> None:
    service, persistence, publisher, adapters = _service(tmp_path, seed_reply="failed")
    harness = await service.create_harness(
        "owner",
        name="a",
        configuration=_config(HarnessKind.GROK, tmp_path),
    )
    created = len(adapters)
    with pytest.raises(DomainError) as exc:
        await service.import_transcript("owner", harness.id, _sample_document())
    assert exc.value.code is ErrorCode.PROTOCOL_ERROR
    assert persistence.states == {}
    assert publisher.events == []
    (adapter,) = adapters[created:]
    assert adapter.closed is True
    await service.stop()


@pytest.mark.asyncio
async def test_import_promotes_candidate_when_publication_fails(tmp_path: Path) -> None:
    service, persistence, publisher, _adapters = _service(tmp_path)
    harness = await service.create_harness(
        "owner",
        name="a",
        configuration=_config(HarnessKind.GROK, tmp_path),
    )
    publisher.fail = True

    snapshot = await service.import_transcript("owner", harness.id, _sample_document())

    conversation_id = snapshot.detail.conversation.id
    assert conversation_id in persistence.states
    assert service._runtime.get_runtime(conversation_id) is not None
    binding = persistence.states[conversation_id].binding
    assert binding is not None
    assert service._runtime.get_candidate(binding.id) is None
    await service.stop()


@pytest.mark.asyncio
async def test_import_export_equivalence(tmp_path: Path) -> None:
    service, _persistence, _publisher, _adapters = _service(tmp_path)
    harness = await service.create_harness(
        "owner",
        name="a",
        configuration=_config(HarnessKind.GROK, tmp_path),
    )
    original = _sample_document()
    snapshot = await service.import_transcript("owner", harness.id, original)
    exported = await service.export_transcript("owner", snapshot.detail.conversation.id)
    assert dump_transcript_document(exported) == dump_transcript_document(original)
    await service.stop()


@pytest.mark.asyncio
async def test_keyed_import_retry_returns_the_first_conversation(tmp_path: Path) -> None:
    service, persistence, _publisher, adapters = _service(tmp_path)
    harness = await service.create_harness(
        "owner", name="a", configuration=_config(HarnessKind.GROK, tmp_path)
    )
    created = len(adapters)

    first = await service.import_transcript(
        "owner", harness.id, _sample_document(), idempotency_key="import-1"
    )
    retry = await service.import_transcript(
        "owner", harness.id, _sample_document(), idempotency_key="import-1"
    )

    assert retry.detail.conversation.id == first.detail.conversation.id
    assert list(persistence.states) == [first.detail.conversation.id]
    # Only the first attempt started and seeded a session.
    assert len(adapters[created:]) == 1
    other = await service.import_transcript(
        "owner", harness.id, _sample_document(), idempotency_key="import-2"
    )
    assert other.detail.conversation.id != first.detail.conversation.id
    await service.stop()


@pytest.mark.asyncio
async def test_concurrent_keyed_imports_seed_once(tmp_path: Path) -> None:
    service, persistence, _publisher, adapters = _service(tmp_path)
    harness = await service.create_harness(
        "owner", name="a", configuration=_config(HarnessKind.GROK, tmp_path)
    )
    created = len(adapters)

    snapshots = await asyncio.gather(
        *(
            service.import_transcript(
                "owner", harness.id, _sample_document(), idempotency_key="import-1"
            )
            for _ in range(3)
        )
    )

    assert len({snapshot.detail.conversation.id for snapshot in snapshots}) == 1
    assert len(persistence.states) == 1
    assert len(adapters[created:]) == 1
    assert service._import_locks == {}
    await service.stop()


@pytest.mark.asyncio
async def test_keyed_import_rejects_a_key_reused_for_another_harness(tmp_path: Path) -> None:
    service, _persistence, _publisher, _adapters = _service(tmp_path)
    config = _config(HarnessKind.GROK, tmp_path)
    harness = await service.create_harness("owner", name="a", configuration=config)
    other = await service.create_harness("owner", name="b", configuration=config)
    await service.import_transcript(
        "owner", harness.id, _sample_document(), idempotency_key="import-1"
    )

    with pytest.raises(DomainError) as exc:
        await service.import_transcript(
            "owner", other.id, _sample_document(), idempotency_key="import-1"
        )
    assert exc.value.code is ErrorCode.IDEMPOTENCY_CONFLICT

    with pytest.raises(DomainError) as blank:
        await service.import_transcript(
            "owner", harness.id, _sample_document(), idempotency_key=" "
        )
    assert blank.value.code is ErrorCode.INVALID_STATE
    await service.stop()


@pytest.mark.asyncio
async def test_keyed_import_keys_are_scoped_per_owner(tmp_path: Path) -> None:
    service, persistence, _publisher, _adapters = _service(tmp_path)
    config = _config(HarnessKind.GROK, tmp_path)
    mine = await service.create_harness("owner", name="a", configuration=config)
    theirs = await service.create_harness("other", name="a", configuration=config)

    a = await service.import_transcript("owner", mine.id, _sample_document(), idempotency_key="k")
    b = await service.import_transcript("other", theirs.id, _sample_document(), idempotency_key="k")

    assert a.detail.conversation.id != b.detail.conversation.id
    assert len(persistence.states) == 2
    await service.stop()


@pytest.mark.asyncio
async def test_keyed_import_losing_a_cross_worker_race_returns_the_winner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, persistence, _publisher, adapters = _service(tmp_path)
    harness = await service.create_harness(
        "owner", name="a", configuration=_config(HarnessKind.GROK, tmp_path)
    )
    first = await service.import_transcript(
        "owner", harness.id, _sample_document(), idempotency_key="import-1"
    )
    lookup = service._imported_conversation
    lookups = 0

    async def not_yet_committed(*args: Any) -> ConversationSnapshot | None:
        # Another worker commits only after this one checked for a replay.
        nonlocal lookups
        lookups += 1
        return None if lookups == 1 else await lookup(*args)

    monkeypatch.setattr(service, "_imported_conversation", not_yet_committed)
    created = len(adapters)

    retry = await service.import_transcript(
        "owner", harness.id, _sample_document(), idempotency_key="import-1"
    )

    assert retry.detail.conversation.id == first.detail.conversation.id
    assert len(persistence.states) == 1
    (loser,) = adapters[created:]
    assert loser.closed is True
    await service.stop()
