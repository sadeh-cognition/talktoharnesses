"""Transcript export, transcript import, and conversation fork seeding."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4, uuid5

from pydantic import ValidationError

from talktoharnesses.application.handoff import (
    HandoffDocument,
    HandoffMessage,
    HandoffTool,
    render_handoff,
)
from talktoharnesses.application.persistence import Persistence
from talktoharnesses.application.transcripts import (
    copied_handoff,
    handoff_to_transcript,
    redact_transcript,
    transcript_to_handoff,
)
from talktoharnesses.domain.enums import ErrorCode
from talktoharnesses.domain.errors import DomainError
from talktoharnesses.domain.events import ConversationEvent, TranscriptImportedPayload
from talktoharnesses.domain.models import (
    ConversationHarnessBinding,
    ConversationSnapshot,
    HarnessConfiguration,
)
from talktoharnesses.domain.transcripts import (
    TranscriptDocument,
    load_transcript_document,
)
from talktoharnesses.domain.transitions import append_events, new_conversation_state
from talktoharnesses.runtime.manager import RuntimeManager

logger = logging.getLogger(__name__)

# Keyed transcript imports and forks derive their conversation ids in disjoint
# UUIDv5 namespaces so keys can never collide across the two operations.
_IMPORT_KEY_NAMESPACE = UUID("6f0b1d3e-3c1a-5b8e-9a57-6e2f4c1d8a90")
_FORK_KEY_NAMESPACE = UUID("8b7d4c21-9e3f-5a1c-b642-1f9a0c8d7e52")

ConfigurationResolver = Callable[[str, HarnessConfiguration], Awaitable[HarnessConfiguration]]
EventPublisher = Callable[[Sequence[ConversationEvent]], Awaitable[None]]


class ConversationSeeder:
    """Owns transcript export/import and conversation fork seeding + key locks."""

    def __init__(
        self,
        persistence: Persistence,
        runtime: RuntimeManager,
        publish: EventPublisher,
        clock: Callable[[], datetime],
        resolve_configuration: ConfigurationResolver,
    ) -> None:
        self._persistence = persistence
        self._runtime = runtime
        self._publish = publish
        self._clock = clock
        self._resolve_configuration = resolve_configuration
        # Keyed imports and forks in flight on this worker, with their waiter count.
        self._locks: dict[UUID, tuple[asyncio.Lock, int]] = {}

    async def export_transcript(
        self,
        owner_id: str,
        conversation_id: UUID,
    ) -> TranscriptDocument:
        handoff, title = await self._persistence.read_retained_export(conversation_id, owner_id)
        return handoff_to_transcript(handoff, title)

    async def import_transcript(
        self,
        owner_id: str,
        harness_id: UUID,
        document: TranscriptDocument | dict[str, Any] | str | bytes,
        *,
        idempotency_key: str | None = None,
    ) -> ConversationSnapshot:
        """Import a transcript as a new conversation seeded into a fresh session.

        Seeding is a full model turn and can outlast a client's request timeout.
        With an ``idempotency_key`` the conversation id is derived from the
        owner and key, so a retry of the same import returns the conversation
        the first attempt created (waiting for it while it still seeds on this
        worker) instead of seeding a second one; a retry naming another harness
        is an idempotency conflict.
        """
        return await self._seeded_once(
            owner_id,
            harness_id,
            idempotency_key,
            lambda conversation_id: self._import_transcript(
                owner_id, harness_id, document, conversation_id
            ),
            namespace=_IMPORT_KEY_NAMESPACE,
        )

    async def fork_conversation(
        self,
        owner_id: str,
        conversation_id: UUID,
        harness_id: UUID,
        *,
        through_turn_id: UUID | None = None,
        approval_subject: str | None = None,
        idempotency_key: str | None = None,
    ) -> ConversationSnapshot:
        """Fork the owner's conversation: a new conversation on ``harness_id``
        that begins with a copy of its history and a fresh session told it.

        The copy is the retained messages and tool results of the turns that
        have ended, under new ids; a turn still queued, running or waiting is
        left out. ``through_turn_id`` names the last turn to copy, which must
        have ended; the turns after it are left out, and without it none is.
        The source is not changed, and nothing links the two
        afterwards: each has its own session, turns and events. The fork has
        no manual title, so it is titled by its first copied prompt until it
        receives one of its own (``_recompute_derived_title``).

        Seeding is a full model turn, as for an import, and ``idempotency_key``
        works as there, per source conversation: a retry returns the fork the
        first attempt made, without reading the source again; a retry naming
        another harness, approval subject, or ``through_turn_id`` is an
        idempotency conflict.
        """

        async def fork(fork_id: UUID) -> ConversationSnapshot:
            copied = await self._persistence.read_retained_handoff(
                conversation_id,
                owner_id=owner_id,
                ended_only=True,
                through_turn_id=through_turn_id,
            )
            return await self._seed_conversation(
                owner_id,
                harness_id,
                copied_handoff(copied),
                fork_id,
                approval_subject=approval_subject,
                fork_through_turn_id=through_turn_id,
            )

        return await self._seeded_once(
            owner_id,
            harness_id,
            idempotency_key,
            fork,
            namespace=_FORK_KEY_NAMESPACE,
            scope_parts=(str(conversation_id),),
            approval_subject=approval_subject,
            check_fork_through_turn=True,
            fork_through_turn_id=through_turn_id,
        )

    async def _seeded_once(
        self,
        owner_id: str,
        harness_id: UUID,
        idempotency_key: str | None,
        create: Callable[[UUID], Awaitable[ConversationSnapshot]],
        *,
        namespace: UUID,
        scope_parts: tuple[str, ...] = (),
        approval_subject: str | None = None,
        check_fork_through_turn: bool = False,
        fork_through_turn_id: UUID | None = None,
    ) -> ConversationSnapshot:
        """``create`` a seeded conversation once per owner, scope, and key."""
        if idempotency_key is None:
            return await create(uuid4())
        if not idempotency_key.strip():
            raise DomainError(ErrorCode.INVALID_STATE, "Idempotency-Key must not be blank")
        conversation_id = uuid5(
            namespace,
            "\0".join((owner_id, *scope_parts, idempotency_key)),
        )
        lock, waiters = self._locks.get(conversation_id, (asyncio.Lock(), 0))
        self._locks[conversation_id] = (lock, waiters + 1)
        try:
            async with lock:
                replay = await self._replayed_conversation(
                    owner_id,
                    harness_id,
                    conversation_id,
                    approval_subject=approval_subject,
                    check_fork_through_turn=check_fork_through_turn,
                    fork_through_turn_id=fork_through_turn_id,
                )
                if replay is not None:
                    return replay
                try:
                    return await create(conversation_id)
                except DomainError:
                    # Another worker committed the same import/fork first.
                    replay = await self._replayed_conversation(
                        owner_id,
                        harness_id,
                        conversation_id,
                        approval_subject=approval_subject,
                        check_fork_through_turn=check_fork_through_turn,
                        fork_through_turn_id=fork_through_turn_id,
                    )
                    if replay is None:
                        raise
                    return replay
        finally:
            lock, waiters = self._locks[conversation_id]
            if waiters == 1:
                del self._locks[conversation_id]
            else:
                self._locks[conversation_id] = (lock, waiters - 1)

    async def _replayed_conversation(
        self,
        owner_id: str,
        harness_id: UUID,
        conversation_id: UUID,
        *,
        approval_subject: str | None = None,
        check_fork_through_turn: bool = False,
        fork_through_turn_id: UUID | None = None,
    ) -> ConversationSnapshot | None:
        """The conversation an earlier import or fork with the same key created, if any."""
        try:
            snapshot = await self._persistence.get_conversation_snapshot(conversation_id, owner_id)
        except DomainError as exc:
            if exc.code is ErrorCode.NOT_FOUND:
                return None
            raise
        through_mismatch = False
        if check_fork_through_turn:
            state = await self._persistence.get_snapshot(conversation_id, owner_id)
            through_mismatch = state.fork_through_turn_id != fork_through_turn_id
        if (
            snapshot.detail.harness_id not in {None, harness_id}
            or (snapshot.detail.conversation.approval_subject or None) != (approval_subject or None)
            or through_mismatch
        ):
            raise DomainError(
                ErrorCode.IDEMPOTENCY_CONFLICT,
                "idempotency key reused with a different payload",
                details={"conversation_id": str(conversation_id)},
            )
        return snapshot

    async def _import_transcript(
        self,
        owner_id: str,
        harness_id: UUID,
        document: TranscriptDocument | dict[str, Any] | str | bytes,
        conversation_id: UUID,
    ) -> ConversationSnapshot:
        try:
            if isinstance(document, TranscriptDocument):
                validated = load_transcript_document(document.model_dump(mode="json"))
            else:
                validated = load_transcript_document(document)
        except ValidationError as exc:
            raise DomainError(ErrorCode.INVALID_STATE, "invalid transcript document") from exc
        patterns = getattr(self._runtime, "_redaction_patterns", ())
        validated = redact_transcript(validated, patterns)
        return await self._seed_conversation(
            owner_id,
            harness_id,
            transcript_to_handoff(validated),
            conversation_id,
            title=validated.title,
        )

    async def _seed_conversation(
        self,
        owner_id: str,
        harness_id: UUID,
        handoff: HandoffDocument,
        conversation_id: UUID,
        *,
        title: str | None = None,
        approval_subject: str | None = None,
        fork_through_turn_id: UUID | None = None,
    ) -> ConversationSnapshot:
        """Create ``conversation_id`` on the harness with ``handoff`` as its
        history: a fresh session is told it, its rows are written as completed
        copied turns, and a bounded ``transcript_imported`` event is committed.
        An import's ``title`` is its manual title; a fork has none."""
        harness = await self._persistence.get_harness(harness_id, owner_id)
        configuration = await self._resolve_configuration(owner_id, harness.configuration)
        now = self._clock()
        binding_id = uuid4()
        binding = ConversationHarnessBinding(
            id=binding_id,
            conversation_id=conversation_id,
            kind=harness.kind,
            configuration=configuration,
            harness_instance_id=harness.id,
            created_at=now,
        )
        try:
            candidate = await self._runtime.start_candidate(
                conversation_id=conversation_id,
                owner_id=owner_id,
                binding_id=binding_id,
                configuration=configuration,
            )
            seed_usage = await self._runtime.seed_candidate(candidate, render_handoff(handoff))
            active = binding.model_copy(
                update={
                    "native_session_id": candidate.session.native_session_id,
                    "session_model": candidate.session.session_model,
                    "session_usage": seed_usage,
                    "launch_snapshot": candidate.launch,
                    "is_active": True,
                }
            )
            state = new_conversation_state(
                owner_id=owner_id,
                now=now,
                binding=active,
                conversation_id=conversation_id,
                capabilities=candidate.launch.capabilities,
            )
            state = state.model_copy(
                update={
                    "conversation": state.conversation.model_copy(
                        update={
                            "title_manual": title,
                            "approval_subject": approval_subject or None,
                            "current_binding_id": active.id,
                        }
                    ),
                    "fork_through_turn_id": fork_through_turn_id,
                }
            )
            turn_count = len({entry.turn_id for entry in handoff.entries})
            state, events = append_events(
                state,
                now,
                [
                    TranscriptImportedPayload(
                        turn_count=turn_count,
                        message_count=sum(
                            isinstance(entry, HandoffMessage) for entry in handoff.entries
                        ),
                        tool_count=sum(isinstance(entry, HandoffTool) for entry in handoff.entries),
                    )
                ],
            )
            committed = await self._persistence.commit_transcript_import(
                state,
                handoff,
                events,
                process=candidate.process_record,
                launch_history_entry=candidate.launch,
            )
        except BaseException:
            await self._runtime.close_candidate(binding_id)
            raise
        try:
            await self._publish(committed)
        except Exception:
            logger.exception(
                "publisher failed after transcript import commit; events remain durable"
            )
        await self._runtime.promote_candidate(conversation_id, binding_id)
        return await self._persistence.get_conversation_snapshot(conversation_id, owner_id)
